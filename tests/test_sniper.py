"""Unit tests - all OCI calls are mocked; no credentials or cloud resources needed."""

import random
from types import SimpleNamespace as NS
from unittest import mock

import oci
import pytest

import oracle_sniper as s

ENV = {
    "OCI_USER_OCID": "ocid1.user.oc1..aaaa",
    "OCI_TENANCY_OCID": "ocid1.tenancy.oc1..bbbb",
    "OCI_FINGERPRINT": "aa:bb:cc:dd:ee:ff:00:11:22:33:44:55:66:77:88:99",
    "OCI_PRIVATE_KEY": "-----BEGIN PRIVATE KEY-----\nxyz\n-----END PRIVATE KEY-----",
    "SSH_PUBLIC_KEY": "ssh-ed25519 AAAAC3Nz test",
}
AD1, AD2, AD3 = ("Abcd:EU-FRANKFURT-1-AD-1", "Abcd:EU-FRANKFURT-1-AD-2",
                 "Abcd:EU-FRANKFURT-1-AD-3")


def svc_err(status, code, message=""):
    return oci.exceptions.ServiceError(status, code, {}, message)


CAPACITY = lambda: svc_err(500, "InternalError", "Out of host capacity.")  # noqa: E731
RATE = lambda: svc_err(429, "TooManyRequests", "Too many requests")  # noqa: E731
QUOTA = lambda: svc_err(400, "LimitExceeded", "The following service limits were exceeded")  # noqa: E731


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, seconds):
        self.t += seconds


def resp(data):
    return NS(data=data, has_next_page=False, next_page=None, headers={})


def make_sniper(env_extra=None, launch_effects=None, instances=None, states=None,
                ads=(AD1, AD2, AD3)):
    cfg = s.load_config({**ENV, **(env_extra or {})})
    compute, network, identity = mock.Mock(), mock.Mock(), mock.Mock()
    identity.list_availability_domains.return_value = resp([NS(name=a) for a in ads])
    compute.list_shapes.return_value = resp([NS(shape="VM.Standard.A1.Flex")])
    compute.list_images.return_value = resp([
        NS(id="img-x86", display_name="Canonical-Ubuntu-24.04-2026.10.01-0"),
        NS(id="img-arm", display_name="Canonical-Ubuntu-24.04-aarch64-2026.10.01-0")])
    network.list_subnets.return_value = resp([NS(
        id="ocid1.subnet.oc1..s", prohibit_public_ip_on_vnic=False, route_table_id="rt",
        availability_domain=None)])
    network.get_route_table.return_value = resp(NS(route_rules=[NS(
        network_entity_id="ocid1.internetgateway.oc1..ig", destination="0.0.0.0/0")]))
    compute.list_instances.return_value = resp(instances or [])
    compute.launch_instance.side_effect = launch_effects or []
    compute.get_instance.side_effect = [resp(NS(lifecycle_state=x)) for x in (states or [])]
    compute.list_vnic_attachments.return_value = resp([NS(lifecycle_state="ATTACHED",
                                                          vnic_id="v")])
    network.get_vnic.return_value = resp(NS(public_ip="1.2.3.4"))
    clock = FakeClock()
    notifier = mock.Mock()
    notifier.telegram = None
    sn = s.Sniper(cfg, compute, network, identity, notifier, clock=clock, sleep=clock.sleep,
                  rng=random.Random(1))
    return sn, compute, notifier, clock


def launched(ad=AD1):
    return resp(NS(id="ocid1.instance.oc1..i", availability_domain=ad))


def launched_ads(compute):
    return [c.args[0].availability_domain for c in compute.launch_instance.call_args_list]


# 1. AD discovery ---------------------------------------------------------------

def test_discovers_all_ads_and_skips_ones_without_shape():
    sn, compute, *_ = make_sniper()
    compute.list_shapes.side_effect = [resp([NS(shape="VM.Standard.A1.Flex")]),
                                       resp([NS(shape="VM.Standard.E2.1.Micro")]),
                                       resp([NS(shape="VM.Standard.A1.Flex")])]
    assert sn.availability_domains() == [AD1, AD3]


def test_ad_override_is_used_alone():
    sn, *_ = make_sniper({"OCI_AVAILABILITY_DOMAIN": AD2})
    assert sn.availability_domains() == [AD2]


# 2 + 3. Rotation and capacity errors -----------------------------------------

def test_capacity_errors_try_every_ad_and_rotate_between_cycles():
    effects = [CAPACITY() for _ in range(12)] + [launched(AD2)]
    sn, compute, notifier, _ = make_sniper({"RUN_MINUTES": "60"}, effects, states=["RUNNING"])
    result = sn.run()
    assert result.status == "success" and result.done
    ads = launched_ads(compute)
    assert ads[:3] == [AD1, AD2, AD3]           # cycle 1, size 1: all ADs
    assert ads[6:9] == [AD2, AD3, AD1]          # cycle 2 starts in the next AD
    notifier.send.assert_called_once()


def test_sizes_tried_in_priority_order():
    sn, compute, *_ = make_sniper(launch_effects=[CAPACITY()] * 3 + [launched()],
                                  states=["RUNNING"])
    sn.run()
    sizes = [c.args[0].shape_config.ocpus for c in compute.launch_instance.call_args_list]
    assert sizes == [2, 2, 2, 1]


# 4. HTTP 429 -------------------------------------------------------------------

def test_rate_limit_backs_off_exponentially_then_resets():
    b = s.Backoff(10, rng=random.Random(0))
    d1, d2, d3 = b.next_delay(), b.next_delay(), b.next_delay()
    assert 5 <= d1 <= 10 and 10 <= d2 <= 20 and 20 <= d3 <= 40
    b.reset()
    assert b.next_delay() <= 10


def test_rate_limit_stops_cycle_and_waits():
    sn, compute, _, clock = make_sniper({"RUN_MINUTES": "60"},
                                        [RATE(), launched()], states=["RUNNING"])
    assert sn.run().status == "success"
    assert compute.launch_instance.call_count == 2
    assert clock.t >= 30  # waited at least half of the base interval


# 5. Classification ---------------------------------------------------------------

@pytest.mark.parametrize("err,kind", [
    (CAPACITY(), s.CAPACITY),
    (RATE(), s.RATE_LIMIT),
    (QUOTA(), s.QUOTA),
    (svc_err(400, "QuotaExceeded", "quota"), s.QUOTA),
    (svc_err(401, "NotAuthenticated", "bad key"), s.AUTH),
    (svc_err(404, "NotAuthorizedOrNotFound", "nope"), s.AUTH),
    (svc_err(503, "ServiceUnavailable", ""), s.TRANSIENT),
    (svc_err(400, "InvalidParameter", "bad"), s.FATAL),
    (s.ConfigError("x"), s.AUTH),
])
def test_classify(err, kind):
    assert s.classify(err) == kind


def test_quota_on_all_sizes_stops_and_notifies():
    sn, compute, notifier, _ = make_sniper(launch_effects=[QUOTA(), QUOTA()])
    result = sn.run()
    assert result.status == "quota" and result.exit_code == s.EXIT_QUOTA and not result.done
    assert compute.launch_instance.call_count == 2  # one per size, not per AD
    notifier.send.assert_called_once()


def test_quota_blocked_size_is_not_retried():
    effects = [QUOTA()] + [CAPACITY()] * 3 + [launched()]
    sn, compute, *_ = make_sniper({"RUN_MINUTES": "60"}, effects, states=["RUNNING"])
    sn.run()
    sizes = [c.args[0].shape_config.ocpus for c in compute.launch_instance.call_args_list]
    assert sizes == [2, 1, 1, 1, 1]


# 6. Existing instance --------------------------------------------------------

def test_existing_running_instance_prevents_launch():
    inst = NS(id="ocid1.instance.oc1..i", lifecycle_state="RUNNING", availability_domain=AD1,
              shape_config=NS(ocpus=2, memory_in_gbs=12))
    sn, compute, notifier, _ = make_sniper(instances=[inst])
    result = sn.run()
    compute.launch_instance.assert_not_called()
    assert result.done and result.status == "success"
    notifier.send.assert_not_called()


def test_existing_stopped_instance_is_left_alone_and_not_success():
    inst = NS(id="i", lifecycle_state="STOPPED", availability_domain=AD1)
    sn, compute, *_ = make_sniper(instances=[inst])
    result = sn.run()
    compute.launch_instance.assert_not_called()
    assert not result.done and result.status == "exists"


def test_terminated_instances_are_ignored():
    inst = NS(id="i", lifecycle_state="TERMINATED", availability_domain=AD1)
    sn, compute, *_ = make_sniper(instances=[inst], launch_effects=[launched()],
                                  states=["RUNNING"])
    assert sn.run().done


def test_transient_launch_error_rechecks_for_instance_before_retrying():
    inst = NS(id="i", lifecycle_state="PROVISIONING", availability_domain=AD1)
    sn, compute, *_ = make_sniper(launch_effects=[svc_err(502, "BadGateway")],
                                  states=["RUNNING"])
    compute.list_instances.side_effect = [resp([]), resp([inst])]
    result = sn.run()
    assert compute.launch_instance.call_count == 1  # no duplicate launch
    assert result.done


# 7 + 8 + 9. Lifecycle polling, timeout, false positives -------------------------

def test_polls_until_running():
    sn, *_ = make_sniper(launch_effects=[launched()],
                         states=["PROVISIONING", "STARTING", "RUNNING"])
    r = sn.run()
    assert r.done and r.details["public_ip"] == "1.2.3.4" and r.details["ocpus"] == 2


def test_provisioning_timeout_is_not_success():
    sn, compute, notifier, _ = make_sniper(launch_effects=[launched()],
                                           states=["PROVISIONING"] * 100)
    r = sn.run()
    assert r.status == "pending" and not r.done
    assert compute.launch_instance.call_count == 1  # never launches a second one
    notifier.send.assert_not_called()


def test_terminated_after_launch_retries_and_is_not_success():
    sn, compute, *_ = make_sniper(launch_effects=[launched(), CAPACITY(), CAPACITY(),
                                                  CAPACITY(), CAPACITY(), CAPACITY()],
                                  states=["TERMINATED"], env_extra={"RUN_MINUTES": "1"})
    r = sn.run()
    assert not r.done and r.status == "deadline"


def test_public_ip_only_read_after_running():
    sn, compute, *_ = make_sniper(launch_effects=[launched()], states=["PROVISIONING"] * 100)
    sn.run()
    compute.list_vnic_attachments.assert_not_called()


def test_deadline_reached_returns_cleanly():
    sn, *_ = make_sniper({"RUN_MINUTES": "3"}, [CAPACITY() for _ in range(200)])
    r = sn.run()
    assert r.status == "deadline" and r.exit_code == 0 and not r.done


# 10. GitHub outputs ----------------------------------------------------------

def test_github_output_written(tmp_path, monkeypatch):
    out = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setattr(s, "make_clients", mock.Mock(side_effect=svc_err(401, "NotAuthenticated")))
    code = s.main(ENV)
    assert code == s.EXIT_CONFIG
    assert out.read_text() == "done=false\nstatus=config\n"


def test_main_success_sets_done(tmp_path, monkeypatch):
    out = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setattr(s, "make_clients", lambda cfg: (None, None, None))
    monkeypatch.setattr(s.Sniper, "run", lambda self: s.Result("success", 0, done=True))
    assert s.main(ENV) == 0
    assert "done=true" in out.read_text()


# 11. Configuration -------------------------------------------------------------

def test_missing_variables_are_reported_without_values():
    with pytest.raises(s.ConfigError) as e:
        s.load_config({"OCI_USER_OCID": "ocid1.user.oc1..x"})
    assert "OCI_TENANCY_OCID" in str(e.value) and "ocid1" not in str(e.value)


def test_defaults_to_frankfurt_and_priority_sizes():
    cfg = s.load_config(ENV)
    assert cfg.region == "eu-frankfurt-1"
    assert cfg.shape_configs == [s.ShapeConfig(2, 12), s.ShapeConfig(1, 6)]
    assert cfg.compartment == ENV["OCI_TENANCY_OCID"]


@pytest.mark.parametrize("raw", ["2-12", "0:6", "1:100", "4:24", "1.5:6"])
def test_invalid_shape_configs_rejected(raw):
    with pytest.raises(s.ConfigError):
        s.load_config({**ENV, "SHAPE_CONFIGS": raw})


def test_private_key_in_ssh_field_rejected():
    with pytest.raises(s.ConfigError):
        s.load_config({**ENV, "SSH_PUBLIC_KEY": "-----BEGIN OPENSSH PRIVATE KEY-----"})


def test_image_selection_never_picks_x86_for_a1():
    cfg = s.load_config(ENV)
    imgs = [NS(id="x", display_name="Canonical-Ubuntu-24.04-2026"),
            NS(id="g", display_name="Canonical-Ubuntu-24.04-aarch64-GPU"),
            NS(id="a", display_name="Canonical-Ubuntu-24.04-aarch64-2026")]
    assert s.choose_image(imgs, cfg).id == "a"
    with pytest.raises(s.ConfigError):
        s.choose_image(imgs[:1], cfg)


def test_private_subnet_override_rejected():
    sn, compute, *_ = make_sniper({"OCI_SUBNET_OCID": "ocid1.subnet.oc1..p"})
    sn.network.get_subnet.return_value = resp(NS(id="p", prohibit_public_ip_on_vnic=True,
                                                 route_table_id="rt"))
    with pytest.raises(s.ConfigError):
        sn.usable_subnets()


# 12. Redaction ---------------------------------------------------------------

def test_redaction():
    text = (f"{ENV['OCI_USER_OCID']} {ENV['OCI_FINGERPRINT']} 10.0.0.1 me@example.com "
            f"{AD1} https://iaas.eu-frankfurt-1.oraclecloud.com/x {ENV['OCI_PRIVATE_KEY']} "
            "123456789:AAEhBOweik9ai2o4h2k3j4h5k6l7m8n9o0pq")
    out = s.redact(text)
    for secret in ("ocid1.user", "aa:bb", "10.0.0.1", "me@example", "Abcd:", "oraclecloud",
                   "xyz", "AAEhBO"):
        assert secret not in out
    assert "EU-FRANKFURT-1-AD-1" in out


def test_log_output_is_redacted(capsys):
    s.log(f"launching in {ENV['OCI_TENANCY_OCID']}")
    assert "bbbb" not in capsys.readouterr().out


# Telegram ---------------------------------------------------------------------

class FakeTelegram:
    def __init__(self, updates=()):
        self.updates = list(updates)
        self.sent = []
        self.calls = []

    def __call__(self, method, params):
        self.calls.append((method, params))
        if method == "getUpdates":
            ups, self.updates = self.updates, []
            return {"ok": True, "result": ups}
        if method == "sendMessage":
            self.sent.append(params)
            return {"ok": True}
        raise AssertionError(method)


def upd(uid, text, chat=111, date=1000):
    return {"update_id": uid, "message": {"text": text, "chat": {"id": chat}, "date": date}}


def bot(http, chat_id="111"):
    return s.TelegramBot("123:TOKEN", chat_id, http=http, now=lambda: 1060)


def test_status_command_answered_only_for_own_chat():
    http = FakeTelegram([upd(1, "/status"), upd(2, "/status", chat=999)])
    b = bot(http)
    assert b.poll(lambda: "STATUS") == 1
    assert http.sent == [{"chat_id": "111", "text": "STATUS"}]
    assert b.offset == 3  # both updates confirmed


def test_old_commands_are_ignored():
    http = FakeTelegram([upd(1, "/status", date=0)])
    assert bot(http).poll(lambda: "x") == 0 and not http.sent


def test_without_chat_id_start_replies_with_chat_id():
    http = FakeTelegram([upd(1, "/start", chat=4242)])
    bot(http, chat_id=None).poll(lambda: "x")
    assert http.sent[0]["chat_id"] == 4242 and "4242" in http.sent[0]["text"]


def test_telegram_only_gets_success_notifications():
    cfg = s.load_config(ENV)
    http = FakeTelegram()
    n = s.Notifier(cfg, bot(http))
    n.send("OCI sniper: quota / service limit", "x")
    n.send("OCI sniper: unexpected error", "x")
    assert http.sent == []
    n.send("OCI instance created", "ip", telegram=True)
    assert len(http.sent) == 1


def test_success_run_sends_telegram_and_status_is_polled_while_waiting():
    http = FakeTelegram([upd(1, "/status")])
    sn, compute, _, clock = make_sniper({"RUN_MINUTES": "60"},
                                        [CAPACITY()] * 6 + [launched()], states=["RUNNING"])
    sn.notifier = s.Notifier(sn.cfg, bot(http))
    sn.telegram = sn.notifier.telegram
    sn.telegram.now = lambda: 1000
    assert sn.run().done
    texts = [m["text"] for m in http.sent]
    assert texts[0].startswith("OCI sniper:")       # /status answered
    assert "ocid1" not in texts[0] and "Abcd" not in texts[0]
    assert texts[-1].startswith("OCI instance created")
    assert len(texts) == 2


def test_telegram_failure_never_breaks_the_run(capsys):
    def boom(method, params):
        raise OSError("https://api.telegram.org/bot123:TOKEN/x")
    b = bot(boom)
    assert b.poll(lambda: "x") == 0 and b.send("hi") is False
    assert "TOKEN" not in capsys.readouterr().out


@pytest.mark.parametrize("key,hint", [
    ("-----BEGIN PUBLIC KEY-----\nabc\n-----END PUBLIC KEY-----", "PUBLIC"),
    ("MIIEvQIBADANBgkqhkiG9w0BAQEFAASC", "whole .pem"),
    ("-----BEGIN ENCRYPTED PRIVATE KEY-----\nx\n-----END ENCRYPTED PRIVATE KEY-----", "PASSPHRASE"),
])
def test_private_key_shape_errors(key, hint):
    with pytest.raises(s.ConfigError) as e:
        s.load_config({**ENV, "OCI_PRIVATE_KEY": key})
    assert hint in str(e.value) and "MIIE" not in str(e.value)


def _real_key():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    k = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                           serialization.NoEncryption()).decode()


def test_preflight_fingerprint_match_and_mismatch(capsys):
    pem = _real_key()
    good = s.key_fingerprint(pem)
    s.preflight(s.load_config({**ENV, "OCI_PRIVATE_KEY": pem, "OCI_FINGERPRINT": good}))
    with pytest.raises(s.ConfigError, match="does not match"):
        s.preflight(s.load_config({**ENV, "OCI_PRIVATE_KEY": pem}))
    out = capsys.readouterr().out
    assert good not in out


def test_preflight_rejects_swapped_ocids():
    pem = _real_key()
    env = {**ENV, "OCI_PRIVATE_KEY": pem, "OCI_FINGERPRINT": s.key_fingerprint(pem),
           "OCI_USER_OCID": ENV["OCI_TENANCY_OCID"], "OCI_TENANCY_OCID": ENV["OCI_USER_OCID"]}
    with pytest.raises(s.ConfigError, match="OCI_USER_OCID"):
        s.preflight(s.load_config(env))
