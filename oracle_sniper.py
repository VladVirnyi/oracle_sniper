"""
OCI Always Free A1 "sniper".

Keeps trying to launch a VM.Standard.A1.Flex instance until Oracle has capacity,
rotating through every availability domain (AD) and every configured size.
Designed to run from GitHub Actions on a schedule; works on any Linux box too.

Safety guarantees:
  * success is reported ONLY when OCI says the instance is exactly RUNNING;
  * never launches if an instance with DISPLAY_NAME already exists (in any
    non-terminated state) - and re-checks after every ambiguous error;
  * never terminates, never switches region, never creates networking;
  * nothing identifying is logged: every log line goes through redact().

All configuration comes from environment variables (see README.md).
"""

from __future__ import annotations

import json
import os
import random
import re
import smtplib
import sys
import time
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from email.message import EmailMessage
from typing import Callable, Iterable, Mapping

import oci

# Exit codes (also exposed as the `status` GitHub output)
EXIT_OK = 0          # success, deadline reached, or "nothing to do"
EXIT_FATAL = 1       # unexpected error
EXIT_QUOTA = 2       # every configuration blocked by a quota / service limit
EXIT_CONFIG = 3      # missing/invalid configuration or authentication failure

TRANSITIONAL_STATES = {"PROVISIONING", "STARTING", "CREATING_IMAGE", "MOVING"}
GONE_STATES = {"TERMINATED", "TERMINATING"}

# --------------------------------------------------------------------------- #
# Logging & redaction - nothing identifying may reach the log
# --------------------------------------------------------------------------- #

_REDACT_PATTERNS = [
    (re.compile(r"-----BEGIN[\s\S]*?-----END[^-]*-----"), "[private key]"),
    (re.compile(r"ocid1\.[A-Za-z0-9._-]+"), "ocid1.***"),
    (re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b"), "x.x.x.x"),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "***@***"),
    # AD names look like "AbCd:EU-FRANKFURT-1-AD-1" - the prefix is tenancy specific
    (re.compile(r"\b[A-Za-z0-9]{4}:([A-Z]{2}-[A-Z]+-\d-AD-\d)\b"), r"****:\1"),
    (re.compile(r"(?:[0-9a-f]{2}:){15}[0-9a-f]{2}", re.I), "**:**"),
    (re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{30,}\b"), "[telegram token]"),
    (re.compile(r"https?://\S+"), "[url]"),  # SDK errors embed OCIDs in URLs
]

IN_GITHUB = os.environ.get("GITHUB_ACTIONS") == "true"


def redact(text: object) -> str:
    text = str(text)
    for pattern, repl in _REDACT_PATTERNS:
        text = pattern.sub(repl, text)
    return text


def mask(value: str | None) -> None:
    """Ask GitHub to mask a value discovered at runtime (belt and braces)."""
    if IN_GITHUB and value:
        print(f"::add-mask::{value}", flush=True)


def log(msg: str, level: str = "INFO") -> None:
    ts = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
    print(f"{ts}Z [{level:<5}] {redact(msg)}", flush=True)


def ad_label(ad: str) -> str:
    """'AbCd:EU-FRANKFURT-1-AD-2' -> 'AD-2' (safe to log)."""
    m = re.search(r"AD-\d+$", ad)
    return m.group(0) if m else "AD-?"


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #


class ConfigError(Exception):
    """Missing or invalid configuration - never worth retrying."""


@dataclass(frozen=True)
class ShapeConfig:
    ocpus: float
    memory_gb: float

    def __str__(self) -> str:
        return f"{self.ocpus:g} OCPU/{self.memory_gb:g} GB"


@dataclass
class Config:
    user: str
    tenancy: str
    fingerprint: str
    private_key: str
    ssh_public_key: str
    region: str = "eu-frankfurt-1"
    key_passphrase: str | None = None
    compartment: str = ""
    subnet_id: str | None = None
    image_id: str | None = None
    availability_domain: str | None = None
    shape: str = "VM.Standard.A1.Flex"
    shape_configs: list[ShapeConfig] = field(
        default_factory=lambda: [ShapeConfig(2, 12), ShapeConfig(1, 6)])
    boot_volume_gb: int = 100
    display_name: str = "free-arm-server"
    os_name: str = "Canonical Ubuntu"
    os_version: str = "24.04"
    run_minutes: float = 25
    retry_interval: float = 60
    capacity_pause: float = 5
    running_timeout: float = 600
    free_max_ocpus: float = 2
    free_max_memory_gb: float = 12
    allow_non_free: bool = False
    notify_on_deadline: bool = False
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 465
    smtp_user: str | None = None
    smtp_pass: str | None = None
    email_to: str | None = None
    telegram_token: str | None = None
    telegram_chat_id: str | None = None

    @property
    def is_flex(self) -> bool:
        return self.shape.endswith(".Flex")

    @property
    def is_arm(self) -> bool:
        return ".A1." in self.shape or ".A2." in self.shape or ".A4." in self.shape

    def oci_config(self) -> dict:
        cfg = {"user": self.user, "tenancy": self.tenancy, "fingerprint": self.fingerprint,
               "key_content": self.private_key, "region": self.region}
        if self.key_passphrase:
            cfg["pass_phrase"] = self.key_passphrase
        return cfg


REQUIRED = ["OCI_USER_OCID", "OCI_TENANCY_OCID", "OCI_FINGERPRINT", "OCI_PRIVATE_KEY",
            "SSH_PUBLIC_KEY"]


def parse_shapes(raw: str) -> list[ShapeConfig]:
    """'2:12,1:6' -> [ShapeConfig(2, 12), ShapeConfig(1, 6)]"""
    shapes: list[ShapeConfig] = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            ocpus, mem = part.split(":")
            shapes.append(ShapeConfig(float(ocpus), float(mem)))
        except ValueError:
            raise ConfigError("SHAPE_CONFIGS must look like '2:12,1:6'") from None
    if not shapes:
        raise ConfigError("SHAPE_CONFIGS is empty")
    return shapes


def validate_shapes(cfg: Config) -> None:
    if not cfg.is_flex:
        return
    for sc in cfg.shape_configs:
        if sc.ocpus < 1 or sc.ocpus != int(sc.ocpus):
            raise ConfigError(f"Invalid size {sc}: OCPUs must be a whole number >= 1")
        # A1.Flex: 1..64 GB of memory per OCPU (OCI docs, "Flexible Shapes")
        per = sc.memory_gb / sc.ocpus
        if cfg.shape == "VM.Standard.A1.Flex" and not 1 <= per <= 64:
            raise ConfigError(f"Invalid size {sc}: A1.Flex needs 1-64 GB per OCPU")
        if not cfg.allow_non_free and (sc.ocpus > cfg.free_max_ocpus
                                       or sc.memory_gb > cfg.free_max_memory_gb):
            raise ConfigError(
                f"Size {sc} exceeds the Always Free limit configured as "
                f"{cfg.free_max_ocpus:g} OCPU/{cfg.free_max_memory_gb:g} GB. "
                "Fix SHAPE_CONFIGS or set ALLOW_NON_FREE=true if you really want it.")


def _truthy(v: str | None) -> bool:
    return (v or "").strip().lower() in ("1", "true", "yes", "on")


def load_config(environ: Mapping[str, str] | None = None) -> Config:
    environ = os.environ if environ is None else environ

    def get(name: str, default: str | None = None) -> str | None:
        value = (environ.get(name) or "").strip()
        return value or default

    missing = [n for n in REQUIRED if not get(n)]
    if missing:
        raise ConfigError(f"Missing required setting(s): {', '.join(missing)}")

    ssh = get("SSH_PUBLIC_KEY") or ""
    if "PRIVATE KEY" in ssh or not ssh.startswith(("ssh-", "ecdsa-", "sk-")):
        raise ConfigError("SSH_PUBLIC_KEY must be the contents of your .pub file "
                          "(starts with 'ssh-'). Never paste a private key there.")

    pk = get("OCI_PRIVATE_KEY") or ""
    if "PUBLIC KEY" in pk:
        raise ConfigError("OCI_PRIVATE_KEY contains a PUBLIC key. Use the private .pem you "
                          "downloaded (e.g. *private*.pem / oci_api_key.pem), not *_public.pem.")
    if "-----BEGIN" not in pk or "-----END" not in pk:
        raise ConfigError("OCI_PRIVATE_KEY must be the whole .pem file including the "
                          "-----BEGIN ...----- and -----END ...----- lines.")
    if "ENCRYPTED" in pk and not get("OCI_KEY_PASSPHRASE"):
        raise ConfigError("OCI_PRIVATE_KEY is encrypted - set the OCI_KEY_PASSPHRASE secret.")

    def num(name: str, default: str, kind: Callable = float):
        raw = get(name, default)
        try:
            value = kind(raw)
        except (TypeError, ValueError):
            raise ConfigError(f"{name} must be a number") from None
        if value <= 0:
            raise ConfigError(f"{name} must be > 0")
        return value

    tenancy = get("OCI_TENANCY_OCID") or ""
    cfg = Config(
        user=get("OCI_USER_OCID") or "",
        tenancy=tenancy,
        fingerprint=get("OCI_FINGERPRINT") or "",
        private_key=(get("OCI_PRIVATE_KEY") or "").replace("\\n", "\n"),
        ssh_public_key=ssh,
        region=get("OCI_REGION", "eu-frankfurt-1") or "eu-frankfurt-1",
        key_passphrase=get("OCI_KEY_PASSPHRASE"),
        compartment=get("OCI_COMPARTMENT_OCID", tenancy) or tenancy,
        subnet_id=get("OCI_SUBNET_OCID"),
        image_id=get("OCI_IMAGE_OCID"),
        availability_domain=get("OCI_AVAILABILITY_DOMAIN"),
        shape=get("SHAPE", "VM.Standard.A1.Flex") or "VM.Standard.A1.Flex",
        shape_configs=parse_shapes(get("SHAPE_CONFIGS", "2:12,1:6") or ""),
        boot_volume_gb=num("BOOT_VOLUME_GB", "100", int),
        display_name=get("DISPLAY_NAME", "free-arm-server") or "free-arm-server",
        os_name=get("OS_NAME", "Canonical Ubuntu") or "Canonical Ubuntu",
        os_version=get("OS_VERSION", "24.04") or "24.04",
        run_minutes=num("RUN_MINUTES", "25"),
        retry_interval=num("RETRY_INTERVAL_SECONDS", "60"),
        capacity_pause=num("CAPACITY_PAUSE_SECONDS", "5"),
        running_timeout=num("RUNNING_TIMEOUT_SECONDS", "600"),
        free_max_ocpus=num("FREE_MAX_OCPUS", "2"),
        free_max_memory_gb=num("FREE_MAX_MEMORY_GB", "12"),
        allow_non_free=_truthy(get("ALLOW_NON_FREE")),
        notify_on_deadline=_truthy(get("NOTIFY_ON_DEADLINE")),
        smtp_host=get("SMTP_HOST", "smtp.gmail.com") or "smtp.gmail.com",
        smtp_port=num("SMTP_PORT", "465", int),
        smtp_user=get("SMTP_USER"),
        smtp_pass=get("SMTP_PASS"),
        email_to=get("EMAIL_TO", get("SMTP_USER")),
        telegram_token=get("TELEGRAM_BOT_TOKEN"),
        telegram_chat_id=get("TELEGRAM_CHAT_ID"),
    )
    if cfg.boot_volume_gb < 50:
        raise ConfigError("BOOT_VOLUME_GB must be >= 50 (OCI minimum)")
    if not cfg.is_flex:
        cfg.shape_configs = [ShapeConfig(0, 0)]  # fixed shapes take no size
    validate_shapes(cfg)
    return cfg


# --------------------------------------------------------------------------- #
# Error classification
# --------------------------------------------------------------------------- #

CAPACITY, RATE_LIMIT, QUOTA, AUTH, TRANSIENT, FATAL = (
    "capacity", "rate_limit", "quota", "auth", "transient", "fatal")


def classify(err: BaseException) -> str:
    if isinstance(err, oci.exceptions.ServiceError):
        status = err.status or 0
        text = f"{err.code} {err.message}".lower()
        if status == 429 or err.code == "TooManyRequests":
            return RATE_LIMIT
        if "capacity" in text:  # "Out of host capacity." (500 InternalError)
            return CAPACITY
        if err.code in ("LimitExceeded", "QuotaExceeded") or "service limit" in text \
                or "quota" in text or "limitexceeded" in text:
            return QUOTA
        if status == 401 or (status == 404 and err.code == "NotAuthorizedOrNotFound"):
            return AUTH
        if status in (409,) or status >= 500 or status == 0:
            return TRANSIENT
        return FATAL
    if isinstance(err, (oci.exceptions.InvalidConfig, oci.exceptions.InvalidPrivateKey,
                        oci.exceptions.MissingPrivateKeyPassphrase, ConfigError)):
        return AUTH
    if isinstance(err, (oci.exceptions.RequestException, oci.exceptions.ConnectTimeout,
                        ConnectionError, TimeoutError)):
        return TRANSIENT
    return FATAL


def describe_error(err: BaseException) -> str:
    """Short, safe description (ServiceError.__str__ leaks OCIDs)."""
    if isinstance(err, oci.exceptions.ServiceError):
        return redact(f"HTTP {err.status} {err.code}: {err.message}")
    return redact(f"{type(err).__name__}: {err}")


class Backoff:
    """Exponential backoff with full jitter for 429s; reset on any other answer."""

    def __init__(self, base: float, cap: float = 300, rng: random.Random | None = None):
        self.base, self.cap, self.failures = base, cap, 0
        self.rng = rng or random.Random()

    def next_delay(self) -> float:
        self.failures += 1
        ceiling = min(self.cap, self.base * 2 ** (self.failures - 1))
        return ceiling / 2 + self.rng.uniform(0, ceiling / 2)

    def reset(self) -> None:
        self.failures = 0


def jitter(seconds: float, rng: random.Random, spread: float = 0.2) -> float:
    return max(0.0, seconds * (1 + rng.uniform(-spread, spread)))


# --------------------------------------------------------------------------- #
# Notifications
# --------------------------------------------------------------------------- #


class TelegramBot:
    """Minimal Telegram Bot API client (stdlib only).

    * send(): one message to the configured chat.
    * poll(): answers /status (and /start, /help) sent by the configured chat.
      Without TELEGRAM_CHAT_ID it replies to /start with the sender's chat id,
      so the id never has to appear in the (public) Actions log.
    """

    MAX_AGE = 15 * 60  # ignore commands older than this (sent while nothing ran)

    def __init__(self, token: str, chat_id: str | None,
                 http: Callable[[str, dict], dict] | None = None,
                 now: Callable[[], float] = time.time):
        self.token, self.chat_id = token, (chat_id or None)
        self._http = http or self._urllib
        self.now = now
        self.offset: int | None = None
        self.failed = False

    def _urllib(self, method: str, params: dict) -> dict:
        url = f"https://api.telegram.org/bot{self.token}/{method}"
        data = urllib.parse.urlencode(
            {k: json.dumps(v) if isinstance(v, (list, dict)) else v for k, v in params.items()}
        ).encode()
        with urllib.request.urlopen(url, data=data, timeout=20) as resp:
            return json.loads(resp.read().decode())

    def call(self, method: str, **params) -> dict | None:
        try:
            result = self._http(method, params)
            self.failed = False
            return result
        except Exception as exc:  # never log the URL: it contains the token
            if not self.failed:
                log(f"Telegram {method} failed: {type(exc).__name__}", "WARN")
            self.failed = True
            return None

    def send(self, text: str, chat_id: str | int | None = None) -> bool:
        target = chat_id if chat_id is not None else self.chat_id
        if target is None:
            log("TELEGRAM_CHAT_ID not set - send /start to the bot to get it.", "WARN")
            return False
        res = self.call("sendMessage", chat_id=target, text=text[:4000])
        return bool(res and res.get("ok"))

    def poll(self, status_text: Callable[[], str]) -> int:
        """Answer pending commands. Returns how many commands were answered."""
        params: dict = {"timeout": 0, "allowed_updates": ["message"]}
        if self.offset is not None:
            params["offset"] = self.offset
        res = self.call("getUpdates", **params)
        if not res or not res.get("ok"):
            return 0
        answered = 0
        for upd in res.get("result", []):
            self.offset = upd["update_id"] + 1  # confirms it server-side
            msg = upd.get("message") or {}
            text = (msg.get("text") or "").strip().split("@")[0].split(" ")[0].lower()
            chat = (msg.get("chat") or {}).get("id")
            if chat is None or not text.startswith("/"):
                continue
            if self.now() - msg.get("date", 0) > self.MAX_AGE:
                continue
            if self.chat_id is None:
                if text in ("/start", "/status", "/help"):
                    self.send(f"Your chat id is {chat}.\nAdd it as the GitHub secret "
                              "TELEGRAM_CHAT_ID to enable notifications and /status.", chat)
                    answered += 1
                continue
            if str(chat) != str(self.chat_id):
                continue  # strangers get no answer at all
            if text == "/status":
                self.send(status_text())
            elif text in ("/start", "/help"):
                self.send("OCI sniper bot.\n/status - what the sniper is doing right now.\n"
                          "You will also get a message when the VPS is RUNNING.")
            else:
                continue
            answered += 1
        return answered


class Notifier:
    """Email for every event; Telegram only for events sent with telegram=True."""

    def __init__(self, cfg: Config, telegram: TelegramBot | None = None):
        self.cfg = cfg
        self.telegram = telegram

    def send(self, subject: str, body: str, telegram: bool = False) -> None:
        self._email(subject, body)
        if telegram and self.telegram:
            if self.telegram.send(f"{subject}\n\n{body}"):
                log("Telegram notification sent.")

    def _email(self, subject: str, body: str) -> None:
        c = self.cfg
        if not (c.smtp_user and c.smtp_pass and c.email_to):
            return
        msg = EmailMessage()
        msg["Subject"], msg["From"], msg["To"] = subject, c.smtp_user, c.email_to
        msg.set_content(body)
        try:
            if c.smtp_port == 465:
                with smtplib.SMTP_SSL(c.smtp_host, c.smtp_port, timeout=30) as s:
                    s.login(c.smtp_user, c.smtp_pass)
                    s.send_message(msg)
            else:
                with smtplib.SMTP(c.smtp_host, c.smtp_port, timeout=30) as s:
                    s.starttls()
                    s.login(c.smtp_user, c.smtp_pass)
                    s.send_message(msg)
            log("Email notification sent.")
        except Exception as exc:  # never let a notification failure hide a result
            log(f"Email failed: {type(exc).__name__}", "WARN")


# --------------------------------------------------------------------------- #
# GitHub Actions integration
# --------------------------------------------------------------------------- #


def set_github_output(key: str, value: str, path: str | None = None) -> None:
    path = path or os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(f"{key}={value}\n")


# --------------------------------------------------------------------------- #
# The sniper
# --------------------------------------------------------------------------- #


@dataclass
class Result:
    status: str          # success | exists | pending | deadline | quota | config | fatal
    exit_code: int
    done: bool = False   # True ONLY when an instance is confirmed RUNNING
    details: dict = field(default_factory=dict)


class Sniper:
    def __init__(self, cfg: Config, compute, network, identity,
                 notifier: Notifier | None = None,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep,
                 rng: random.Random | None = None):
        self.cfg, self.compute, self.network, self.identity = cfg, compute, network, identity
        self.notifier = notifier or Notifier(cfg)
        self.clock, self._sleep = clock, sleep
        self.rng = rng or random.Random()
        self.backoff = Backoff(cfg.retry_interval, rng=self.rng)
        self.deadline = clock() + cfg.run_minutes * 60
        self.telegram = self.notifier.telegram
        self.last_poll = float("-inf")
        self.started = time.time()
        self.phase = "starting"
        self.cycles = 0
        self.attempts = 0
        self.last_result: dict[str, str] = {}
        self.ad_names: list[str] = []

    # -- small helpers ------------------------------------------------------ #

    def sleep(self, seconds: float) -> None:
        """Sleep until the deadline at most, answering Telegram commands meanwhile."""
        end = self.clock() + max(0.0, min(seconds, self.deadline - self.clock()))
        while (remaining := end - self.clock()) > 0:
            self._sleep(min(remaining, 15) if self.telegram else remaining)
            self.poll_telegram()

    def poll_telegram(self, force: bool = False) -> None:
        if not self.telegram or (not force and self.clock() - self.last_poll < 15):
            return
        self.last_poll = self.clock()
        self.telegram.poll(self.status_text)

    def status_text(self) -> str:
        """Human-readable status for /status - no OCIDs, IPs or AD prefixes."""
        mins = (time.time() - self.started) / 60
        lines = [f"OCI sniper: {self.phase}",
                 f"Region: {self.cfg.region} | {self.cfg.shape}",
                 f"Sizes: {', '.join(map(str, self.cfg.shape_configs))}",
                 f"This run: {mins:.0f} min, {self.cycles} cycle(s), {self.attempts} launch "
                 f"attempt(s), {max(self.time_left(), 0) / 60:.0f} min left"]
        if self.ad_names:
            lines.append("ADs: " + ", ".join(self.ad_names))
        for ad, res in sorted(self.last_result.items()):
            lines.append(f"  {ad}: {res}")
        return "\n".join(lines)

    def note(self, ad: str, sc: ShapeConfig, result: str) -> None:
        self.last_result[ad_label(ad)] = f"{sc} - {result} at {time.strftime('%H:%M', time.gmtime())} UTC"

    def time_left(self) -> float:
        return self.deadline - self.clock()

    def read_call(self, fn: Callable, *args, attempts: int = 4, **kwargs):
        """Read-only API call with our own retry for 429 / transient errors."""
        for i in range(attempts):
            try:
                result = fn(*args, **kwargs)
                self.backoff.reset()
                return result
            except Exception as err:
                kind = classify(err)
                if kind not in (RATE_LIMIT, TRANSIENT) or i == attempts - 1:
                    raise
                delay = self.backoff.next_delay() if kind == RATE_LIMIT else jitter(5, self.rng)
                log(f"{kind} on read ({describe_error(err)}), retrying in {delay:.0f}s", "WARN")
                self._sleep(delay)
        raise AssertionError("unreachable")

    def list_all(self, fn: Callable, **kwargs) -> list:
        """Follow pagination ourselves: oci.pagination helpers add hidden SDK retries."""
        items: list = []
        page = None
        while True:
            extra = {"page": page} if page else {}
            response = self.read_call(fn, **kwargs, **extra)
            items.extend(response.data)
            if not getattr(response, "has_next_page", False):
                return items
            page = response.next_page

    # -- discovery ---------------------------------------------------------- #

    def availability_domains(self) -> list[str]:
        if self.cfg.availability_domain:
            mask(self.cfg.availability_domain)
            log(f"Using configured availability domain {ad_label(self.cfg.availability_domain)}")
            return [self.cfg.availability_domain]
        ads = [a.name for a in self.read_call(
            self.identity.list_availability_domains, compartment_id=self.cfg.tenancy).data]
        if not ads:
            raise ConfigError("No availability domains found - check region / credentials.")
        for a in ads:
            mask(a)
        # Drop ADs that do not offer the shape at all (cheap: once per run).
        offered = []
        for a in ads:
            try:
                shapes = self.list_all(self.compute.list_shapes,
                                       compartment_id=self.cfg.compartment,
                                       availability_domain=a)
                if any(s.shape == self.cfg.shape for s in shapes):
                    offered.append(a)
                else:
                    log(f"{ad_label(a)} does not offer {self.cfg.shape}; skipping it")
            except Exception as err:  # unsure -> keep trying that AD
                log(f"Could not list shapes in {ad_label(a)} ({describe_error(err)}); keeping it",
                    "WARN")
                offered.append(a)
        if not offered:
            raise ConfigError(f"No availability domain in {self.cfg.region} offers {self.cfg.shape}")
        log(f"Availability domains to rotate: {', '.join(ad_label(a) for a in offered)}")
        return offered

    def subnet_for(self, subnets: list, ad: str):
        """Regional subnets fit every AD; AD-specific subnets only their own AD."""
        for s in subnets:
            if not getattr(s, "availability_domain", None) or s.availability_domain == ad:
                return s.id
        return None

    def usable_subnets(self) -> list:
        if self.cfg.subnet_id:
            sub = self.read_call(self.network.get_subnet, self.cfg.subnet_id).data
            if sub.prohibit_public_ip_on_vnic:
                raise ConfigError("OCI_SUBNET_OCID is a private subnet; a public IP cannot be "
                                  "assigned. Use a public subnet.")
            if not self.has_internet_route(sub.route_table_id):
                log("Configured subnet has no 0.0.0.0/0 route to an internet gateway - "
                    "the instance may be unreachable.", "WARN")
            return [sub]
        subnets = self.list_all(self.network.list_subnets, compartment_id=self.cfg.compartment,
                                lifecycle_state="AVAILABLE")
        usable = [s for s in subnets if not s.prohibit_public_ip_on_vnic
                  and self.has_internet_route(s.route_table_id)]
        if not usable:
            raise ConfigError("No public subnet with an internet gateway found. In the OCI "
                              "console: Networking > Virtual Cloud Networks > Start VCN Wizard "
                              "> 'Create VCN with Internet Connectivity'.")
        # Regional subnets first: they work in every AD.
        usable.sort(key=lambda s: bool(getattr(s, "availability_domain", None)))
        log(f"Found {len(usable)} internet-connected public subnet(s).")
        return usable

    def has_internet_route(self, route_table_id: str) -> bool:
        try:
            rules = self.read_call(self.network.get_route_table,
                                   route_table_id).data.route_rules or []
        except oci.exceptions.ServiceError:
            return False
        return any((r.network_entity_id or "").startswith("ocid1.internetgateway")
                   and r.destination == "0.0.0.0/0" for r in rules)

    def pick_image(self) -> str:
        if self.cfg.image_id:
            return self.cfg.image_id
        images = self.list_all(
            self.compute.list_images, compartment_id=self.cfg.compartment,
            operating_system=self.cfg.os_name, operating_system_version=self.cfg.os_version, shape=self.cfg.shape,
            lifecycle_state="AVAILABLE", sort_by="TIMECREATED", sort_order="DESC")
        return choose_image(images, self.cfg).id

    # -- instance lifecycle ------------------------------------------------- #

    def existing_instance(self):
        instances = self.list_all(self.compute.list_instances, compartment_id=self.cfg.compartment,
                                  display_name=self.cfg.display_name)
        alive = [i for i in instances if i.lifecycle_state not in GONE_STATES]
        return alive[0] if alive else None

    def wait_until_running(self, instance_id: str, timeout: float | None = None) -> str | None:
        """Poll until RUNNING / gone / timeout. Returns the last seen state."""
        end = self.clock() + (timeout if timeout is not None else self.cfg.running_timeout)
        state = None
        while True:
            try:
                state = self.read_call(self.compute.get_instance, instance_id).data.lifecycle_state
            except Exception as err:
                log(f"Could not read instance state: {describe_error(err)}", "WARN")
            if state == "RUNNING" or state in GONE_STATES:
                return state
            if self.clock() >= end:
                return state
            log(f"Instance state: {state}; waiting...")
            self.phase = f"instance {state}, waiting for RUNNING"
            self._sleep(10)
            self.poll_telegram()

    def public_ip(self, instance_id: str) -> str | None:
        atts = self.list_all(self.compute.list_vnic_attachments,
                             compartment_id=self.cfg.compartment, instance_id=instance_id)
        for att in atts:
            if att.lifecycle_state == "ATTACHED":
                vnic = self.read_call(self.network.get_vnic, att.vnic_id).data
                if vnic.public_ip:
                    return vnic.public_ip
        return None

    def handle_existing(self, inst) -> Result:
        mask(inst.id)
        state = inst.lifecycle_state
        log(f"An instance named DISPLAY_NAME already exists (state {state}); not launching.")
        if state in TRANSITIONAL_STATES:
            state = self.wait_until_running(inst.id, min(self.cfg.running_timeout,
                                                         max(self.time_left(), 60)))
        if state == "RUNNING":
            return self.success(inst, state, sc=None, notify=False)
        if state in GONE_STATES:
            return Result("pending", EXIT_OK, details={"state": state})
        log(f"Existing instance is {state}; leaving it alone. Next run will check again.")
        return Result("exists" if state not in TRANSITIONAL_STATES else "pending", EXIT_OK,
                      details={"state": state})

    def success(self, inst, state: str, sc: ShapeConfig | None, notify: bool = True) -> Result:
        ip = self.public_ip(inst.id)
        mask(ip)
        shape_cfg = getattr(inst, "shape_config", None)
        ocpus = sc.ocpus if sc else getattr(shape_cfg, "ocpus", None)
        mem = sc.memory_gb if sc else getattr(shape_cfg, "memory_in_gbs", None)
        details = {"name": self.cfg.display_name, "region": self.cfg.region,
                   "availability_domain": inst.availability_domain, "shape": self.cfg.shape,
                   "ocpus": ocpus, "memory_gb": mem, "public_ip": ip, "ocid": inst.id,
                   "state": state}
        log(f"SUCCESS: instance is RUNNING in {ad_label(inst.availability_domain or '')} "
            f"({ocpus} OCPU / {mem} GB). Details sent via notifications only.")
        if notify:
            ip_text = ip or "(not assigned - check the console)"
            self.notifier.send(
                "OCI instance created",
                f"Your Oracle Cloud instance is RUNNING.\n\n"
                f"Name:      {details['name']}\nRegion:    {details['region']}\n"
                f"AD:        {details['availability_domain']}\nShape:     {details['shape']}\n"
                f"OCPUs:     {ocpus}\nRAM:       {mem} GB\nPublic IP: {ip_text}\n"
                f"OCID:      {inst.id}\n\nConnect:   ssh -i <your-private-key> ubuntu@{ip_text}\n"
                f"\nThe GitHub workflow will now disable itself.\n", telegram=True)
        return Result("success", EXIT_OK, done=True, details=details)

    # -- launching ---------------------------------------------------------- #

    def launch_details(self, ad: str, sc: ShapeConfig, subnet_id: str, image_id: str):
        m = oci.core.models
        return m.LaunchInstanceDetails(
            compartment_id=self.cfg.compartment,
            availability_domain=ad,
            display_name=self.cfg.display_name,
            shape=self.cfg.shape,
            shape_config=m.LaunchInstanceShapeConfigDetails(
                ocpus=sc.ocpus, memory_in_gbs=sc.memory_gb) if self.cfg.is_flex else None,
            source_details=m.InstanceSourceViaImageDetails(
                image_id=image_id, boot_volume_size_in_gbs=self.cfg.boot_volume_gb),
            create_vnic_details=m.CreateVnicDetails(subnet_id=subnet_id, assign_public_ip=True),
            metadata={"ssh_authorized_keys": self.cfg.ssh_public_key},
        )

    def run(self) -> Result:
        self.poll_telegram(force=True)
        existing = self.existing_instance()
        if existing:
            return self.handle_existing(existing)

        ads = self.availability_domains()
        self.ad_names = [ad_label(a) for a in ads]
        subnets = self.usable_subnets()
        image_id = self.pick_image()
        plan = [(ad, self.subnet_for(subnets, ad)) for ad in ads]
        plan = [(ad, sn) for ad, sn in plan if sn]
        if not plan:
            raise ConfigError("No subnet usable in any availability domain")
        sizes = ", ".join(map(str, self.cfg.shape_configs)) if self.cfg.is_flex else "fixed"
        log(f"Region {self.cfg.region} | {self.cfg.shape} | sizes: {sizes} | "
            f"{len(plan)} AD(s) | deadline {self.cfg.run_minutes:g} min")

        quota_blocked: set[ShapeConfig] = set()
        cycle = 0
        while True:
            cycle += 1
            self.cycles = cycle
            self.phase = "searching for capacity"
            offset = (cycle - 1) % len(plan)
            rotated = plan[offset:] + plan[:offset]   # start in a different AD each cycle
            cycle_delay = jitter(self.cfg.retry_interval, self.rng)
            rate_limited = False
            for sc in self.cfg.shape_configs:
                if rate_limited:
                    break
                if sc in quota_blocked:
                    continue
                for ad, subnet_id in rotated:
                    if self.time_left() <= 0:
                        break
                    label = f"#{cycle} {ad_label(ad)} {sc if self.cfg.is_flex else 'fixed'}"
                    self.attempts += 1
                    try:
                        inst = self.compute.launch_instance(
                            self.launch_details(ad, sc, subnet_id, image_id),
                            opc_retry_token=uuid.uuid4().hex).data
                    except Exception as err:
                        kind = classify(err)
                        if kind == CAPACITY:
                            self.backoff.reset()
                            log(f"{label}: out of capacity")
                            self.note(ad, sc, "out of capacity")
                            self.sleep(jitter(self.cfg.capacity_pause, self.rng))
                            continue
                        if kind == RATE_LIMIT:
                            cycle_delay = self.backoff.next_delay()
                            rate_limited = True
                            self.note(ad, sc, "rate limited (429)")
                            log(f"{label}: rate limited (429), backing off {cycle_delay:.0f}s",
                                "WARN")
                            break
                        if kind == QUOTA:
                            self.backoff.reset()
                            log(f"{label}: quota/service limit - {describe_error(err)}", "WARN")
                            quota_blocked.add(sc)  # limits are tenancy wide, not per AD
                            self.note(ad, sc, "quota / service limit")
                            break
                        if kind == TRANSIENT:
                            log(f"{label}: transient error {describe_error(err)}", "WARN")
                            # The launch may have gone through despite the error.
                            existing = self.existing_instance()
                            if existing:
                                return self.handle_existing(existing)
                            self.sleep(jitter(10, self.rng))
                            continue
                        raise
                    self.backoff.reset()
                    mask(inst.id)
                    log(f"{label}: launch accepted! Waiting for RUNNING...")
                    self.note(ad, sc, "launch accepted")
                    state = self.wait_until_running(inst.id)
                    if state == "RUNNING":
                        return self.success(inst, state, sc)
                    if state in GONE_STATES:
                        log(f"Instance went to {state} (capacity reclaimed). Retrying.", "WARN")
                        continue
                    # Still provisioning (or unknown): never launch a second one.
                    log(f"Instance still {state} after timeout - NOT treating as success. "
                        "The next run will re-check it.", "WARN")
                    return Result("pending", EXIT_OK, details={"state": state})

            if len(quota_blocked) == len(self.cfg.shape_configs):
                self.notifier.send(
                    "OCI sniper: quota / service limit",
                    "Every configured size was refused with a quota or service-limit error.\n"
                    "You probably already use your Always Free A1 quota on another instance, "
                    "or the tenancy limit is lower than SHAPE_CONFIGS.\n")
                return Result("quota", EXIT_QUOTA)
            if self.time_left() <= cycle_delay:
                log(f"Deadline reached after {cycle} cycle(s) without capacity. "
                    "The next scheduled run will retry.")
                if self.cfg.notify_on_deadline:
                    self.notifier.send("OCI sniper: no capacity this run",
                                       f"{cycle} cycle(s) over {len(plan)} AD(s), no capacity.")
                return Result("deadline", EXIT_OK)
            self.sleep(cycle_delay)
            # Before the next cycle make sure nothing appeared (e.g. a manual launch).
            existing = self.existing_instance()
            if existing:
                return self.handle_existing(existing)


def choose_image(images: Iterable, cfg: Config):
    """Newest official, non-minimal, non-GPU image of the right architecture."""
    images = list(images)
    def ok(i) -> bool:
        name = (i.display_name or "").lower()
        if "gpu" in name or "minimal" in name:
            return False
        if cfg.is_arm:
            return "aarch64" in name
        return "aarch64" not in name
    chosen = next((i for i in images if ok(i)), None)
    if chosen is None:
        raise ConfigError(f"No {'ARM64 ' if cfg.is_arm else ''}image found for "
                          f"{cfg.os_name} {cfg.os_version} on {cfg.shape}. Set OCI_IMAGE_OCID.")
    log(f"Using image: {chosen.display_name}")  # public Oracle image name, not secret
    return chosen


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #


def key_fingerprint(private_key_pem: str, passphrase: str | None = None) -> str:
    """OCI API key fingerprint: MD5 of the DER public key, as aa:bb:..."""
    import hashlib
    from cryptography.hazmat.primitives import serialization
    key = oci.signer.load_private_key(private_key_pem.strip(), passphrase)
    der = key.public_key().public_bytes(serialization.Encoding.DER,
                                        serialization.PublicFormat.SubjectPublicKeyInfo)
    digest = hashlib.md5(der).hexdigest()  # noqa: S324 - OCI's own fingerprint format
    return ":".join(digest[i:i + 2] for i in range(0, 32, 2))


def preflight(cfg: Config) -> None:
    """Catch the usual 401 causes locally. Logs only match / mismatch, never values."""
    checks = [("OCI_USER_OCID", cfg.user, "ocid1.user."),
              ("OCI_TENANCY_OCID", cfg.tenancy, "ocid1.tenancy.")]
    for name, value, prefix in checks:
        if not value.startswith(prefix):
            raise ConfigError(f"{name} must start with '{prefix}' - check it is the right OCID "
                              "(user and tenancy swapped?)")
    if cfg.compartment != cfg.tenancy and not cfg.compartment.startswith("ocid1.compartment."):
        raise ConfigError("OCI_COMPARTMENT_OCID must start with 'ocid1.compartment.' "
                          "(or leave it empty to use the tenancy)")
    fp = cfg.fingerprint.strip().lower()
    if not re.fullmatch(r"(?:[0-9a-f]{2}:){15}[0-9a-f]{2}", fp):
        raise ConfigError("OCI_FINGERPRINT must look like 'aa:bb:...' (16 hex pairs) - copy it "
                          "from My profile > API keys")
    if key_fingerprint(cfg.private_key, cfg.key_passphrase) != fp:
        raise ConfigError("OCI_FINGERPRINT does not match OCI_PRIVATE_KEY. Copy the fingerprint "
                          "shown next to THIS key in My profile > API keys (or upload this key's "
                          "public part there).")
    log("Preflight OK: OCID types valid, fingerprint matches the private key.")


def make_clients(cfg: Config):
    preflight(cfg)
    oc = cfg.oci_config()
    oci.config.validate_config(oc)
    # Disable SDK retries: our own loop decides when and how to retry.
    kw = {"retry_strategy": oci.retry.NoneRetryStrategy()}
    return (oci.core.ComputeClient(oc, **kw), oci.core.VirtualNetworkClient(oc, **kw),
            oci.identity.IdentityClient(oc, **kw))


def main(environ: Mapping[str, str] | None = None) -> int:
    cfg = None
    notifier = None
    try:
        cfg = load_config(environ)
        bot = TelegramBot(cfg.telegram_token, cfg.telegram_chat_id) if cfg.telegram_token else None
        notifier = Notifier(cfg, bot)
        compute, network, identity = make_clients(cfg)
        result = Sniper(cfg, compute, network, identity, notifier).run()
    except Exception as err:
        kind = classify(err)
        msg = describe_error(err)
        if kind == AUTH:
            if isinstance(err, oci.exceptions.ServiceError):
                msg += (" (check OCI_USER_OCID / OCI_TENANCY_OCID / OCI_FINGERPRINT / "
                        "OCI_PRIVATE_KEY, the region and IAM policies)")
            result = Result("config", EXIT_CONFIG)
            subject = "OCI sniper: configuration/authentication error"
        else:
            result = Result("fatal", EXIT_FATAL)
            subject = "OCI sniper: unexpected error"
        log(msg, "ERROR")
        if notifier:
            notifier.send(subject, msg)
    set_github_output("done", "true" if result.done else "false")
    set_github_output("status", result.status)
    log(f"Finished with status={result.status}")
    return result.exit_code


if __name__ == "__main__":
    sys.exit(main())
