# OCI Free ARM Instance Sniper (Frankfurt edition)

Oracle Cloud's **Always Free ARM instance** (`VM.Standard.A1.Flex`) is often unavailable in
popular regions such as **Frankfurt (`eu-frankfurt-1`)**, failing with **"Out of host capacity"**.

This project runs entirely on **GitHub Actions**. Every scheduled run keeps retrying for
`RUN_MINUTES`, rotating through **every availability domain** and every configured size. As soon
as Oracle accepts a launch **and the instance reaches `RUNNING`**, you get an email and/or Telegram
message and the workflow **disables itself**.

> **No guarantees.** Oracle capacity is never guaranteed — rotating ADs only maximises the number
> of chances. GitHub **scheduled runs are best-effort**: they can start late or be skipped under load.

- No PC or server has to stay on
- Safe in a public repo: no OCIDs, IPs, emails, fingerprints or keys are ever printed to the logs
- Never creates duplicates, never terminates anything, never switches region, never creates networking

---

## Architecture

```
oracle_sniper.py
  load_config()      env vars -> validated Config (fails fast, names missing vars only)
  classify()         OCI errors -> capacity | rate_limit | quota | auth | transient | fatal
  Backoff / jitter   exponential backoff + jitter for HTTP 429, reset after any other answer
  Sniper.run()
    1. existing_instance()        an instance named DISPLAY_NAME exists? -> never launch
    2. availability_domains()     all ADs offering SHAPE (or the OCI_AVAILABILITY_DOMAIN override)
    3. usable_subnets()           public subnets with a 0.0.0.0/0 route to an internet gateway
    4. pick_image()               newest official Ubuntu 24.04 *aarch64* image for the shape
    5. retry cycles until deadline:
         for each size (priority order, quota-blocked sizes skipped):
           for each AD (start AD rotates every cycle):
             launch -> capacity? short pause, next AD
                    -> 429?      exponential backoff, end cycle
                    -> quota?    block this size for the rest of the run
                    -> transient? re-check for an instance (the launch may have succeeded)
             accepted -> poll lifecycle until RUNNING (only then: public IP, success)
  Notifier           email (SMTP) for every event; Telegram only for success
  TelegramBot        answers /status between attempts (stdlib only, no extra dependency)
.github/workflows/oci-sniper.yml
  test -> snipe -> disable (only if snipe reported done=true, i.e. confirmed RUNNING)
```

The OCI SDK's built-in retries are disabled (clients use `NoneRetryStrategy`, pagination is done
by the script) so they never fight the custom retry strategy. Every `launch_instance` call carries
an `opc-retry-token` for idempotency.

### Run outcomes

| `status` output | Meaning | Exit code | Workflow disabled? |
|---|---|---|---|
| `success` | instance confirmed `RUNNING` (new or already existing) | 0 | **yes** |
| `pending` | launched but still provisioning at timeout — next run re-checks it | 0 | no |
| `exists` | an instance with that name exists but is e.g. `STOPPED` — left alone | 0 | no |
| `deadline` | no capacity this run | 0 | no |
| `quota` | every size refused by a quota / service limit | 2 | no |
| `config` | missing settings or authentication failure | 3 | no |
| `fatal` | unexpected error | 1 | no |

---

## Setup

### 1. Your own copy
Fork this repository (or copy the files into a new one). On a fork, open **Actions** and click
*"I understand my workflows, go ahead and enable them"*.

> **Public vs private.** Public repositories get unlimited standard Actions minutes. **Private
> repositories get only 2,000 free minutes/month**, and each run is billed per job, rounded up
> to whole minutes. The default schedule (25-minute run every 15 minutes) would burn that in about
> a day. For a private repo set `RUN_MINUTES=3` and change the cron to every 3 hours
> (`0 */3 * * *`, ~240 runs × ~6 min ≈ 1,450 min/month) — far fewer chances at capacity.
> Keeping the repo public is the practical option; secrets stay encrypted either way.

### 2. Create an OCI API key
1. OCI Console → profile icon → **My profile** → **API keys** → **Add API key**
2. **Generate API key pair**, **Download private key** (`.pem`), then **Add**
3. From the *Configuration file preview* note `user`, `fingerprint`, `tenancy` and `region`

Your **home region must be Frankfurt** (`eu-frankfurt-1`) for Always Free compute there. The script
never switches regions on its own.

### 3. Create a network (once)
OCI Console → **Networking → Virtual Cloud Networks → Start VCN Wizard → Create VCN with Internet
Connectivity**. The script auto-detects a public subnet whose route table sends `0.0.0.0/0` to an
internet gateway (regional subnets preferred). It never creates networking itself.

### 4. Create an SSH key
```bash
ssh-keygen -t ed25519 -f oci_ssh
```
Contents of `oci_ssh.pub` → secret `SSH_PUBLIC_KEY`. Keep `oci_ssh` private. **Never commit it.**

### 5. GitHub Secrets
Repository → **Settings → Secrets and variables → Actions → Secrets → New repository secret**

| Secret | Value | Required |
|---|---|---|
| `OCI_USER_OCID` | `user` from the configuration preview | **yes** |
| `OCI_TENANCY_OCID` | `tenancy` | **yes** |
| `OCI_FINGERPRINT` | `fingerprint` | **yes** |
| `OCI_PRIVATE_KEY` | full `.pem` contents including BEGIN/END lines | **yes** |
| `SSH_PUBLIC_KEY` | contents of `oci_ssh.pub` | **yes** |
| `OCI_KEY_PASSPHRASE` | only if the API key has a passphrase | no |
| `OCI_COMPARTMENT_OCID` | defaults to the root compartment (tenancy) | no |
| `OCI_SUBNET_OCID` | a specific public subnet; empty = auto-detect | no |
| `OCI_IMAGE_OCID` | a specific image; empty = newest Ubuntu 24.04 aarch64 | no |
| `OCI_AVAILABILITY_DOMAIN` | e.g. `XXXX:EU-FRANKFURT-1-AD-2`; empty = rotate through **all** ADs | no |
| `SMTP_USER`, `SMTP_PASS`, `EMAIL_TO` | email notifications (Gmail: use an app password) | no |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | Telegram: success message + `/status` command (see Notifications) | no |

### 6. GitHub Variables (optional, visible in logs)
Same page → **Variables** tab.

| Variable | Default | Meaning |
|---|---|---|
| `OCI_REGION` | `eu-frankfurt-1` | must be your home region |
| `SHAPE` | `VM.Standard.A1.Flex` | instance shape |
| `SHAPE_CONFIGS` | `2:12,1:6` | `OCPU:RAM_GB` sizes in priority order |
| `BOOT_VOLUME_GB` | `100` | boot disk (min 50; Always Free block storage total is 200 GB) |
| `DISPLAY_NAME` | `free-arm-server` | instance name; also the duplicate-detection key |
| `RUN_MINUTES` | `25` | how long one run keeps retrying (must fit the 40-min job timeout incl. ~10 min of RUNNING polling) |
| `RETRY_INTERVAL_SECONDS` | `60` | base pause between cycles (±20 % jitter); also the 429 backoff base |
| `NOTIFY_ON_DEADLINE` | `false` | `true` = notify after every run without capacity (noisy: up to 96/day) |

Advanced (set as env in the workflow if needed): `CAPACITY_PAUSE_SECONDS` (5),
`RUNNING_TIMEOUT_SECONDS` (600), `OS_NAME`, `OS_VERSION`, `SMTP_HOST`, `SMTP_PORT`,
`FREE_MAX_OCPUS` (2), `FREE_MAX_MEMORY_GB` (12), `ALLOW_NON_FREE` (false).

**Always Free limits.** Sizes larger than `FREE_MAX_OCPUS` / `FREE_MAX_MEMORY_GB` are rejected
before any API call unless `ALLOW_NON_FREE=true`. The defaults (2 OCPU / 12 GB total) follow
2026 reports that Oracle halved the A1 allowance from 4 OCPU / 24 GB; check the current
[Always Free resources](https://docs.oracle.com/iaas/Content/FreeTier/resourceref.htm) page and
adjust if it differs. The limit is **per tenancy** — other A1 instances count against it.
A smaller size is not necessarily easier to get.

### 7. Start a manual run
**Actions → OCI A1 Sniper → Run workflow.** Example log:
```
2026-12-03 10:01:12Z [INFO ] Availability domains to rotate: AD-1, AD-2, AD-3
2026-12-03 10:01:13Z [INFO ] Using image: Canonical-Ubuntu-24.04-aarch64-2026.10.31-0
2026-12-03 10:01:13Z [INFO ] Region eu-frankfurt-1 | VM.Standard.A1.Flex | sizes: 2 OCPU/12 GB, 1 OCPU/6 GB | 3 AD(s) | deadline 25 min
2026-12-03 10:01:14Z [INFO ] #1 AD-1 2 OCPU/12 GB: out of capacity
2026-12-03 10:01:20Z [INFO ] #1 AD-2 2 OCPU/12 GB: out of capacity
```

### How scheduled runs work
The cron in `.github/workflows/oci-sniper.yml` (`*/15 * * * *`) starts a run every ~15 minutes;
edit that line to change it. GitHub may delay or drop scheduled runs. A `concurrency` group allows
only one run at a time — a queued run waits, and because every run (and every retry cycle)
first checks for an instance named `DISPLAY_NAME`, a queued run can never create a duplicate.
GitHub disables schedules after 60 days without repository activity; re-enable from Actions.

### Notifications
**Email** (if `SMTP_*` set) is sent for: success (name, region, AD, shape, OCPUs, RAM, public IP,
OCID), quota/service-limit stops, configuration/auth errors, unexpected errors, and — only with
`NOTIFY_ON_DEADLINE=true` — runs ending without capacity.

**Telegram** is quiet on purpose: it sends **only the success message** (VPS confirmed `RUNNING`)
and answers your commands:

| Command | Answer |
|---|---|
| `/status` | phase, run time, cycles, launch attempts, minutes left, last result per AD |
| `/start`, `/help` | short help (or your chat id, if `TELEGRAM_CHAT_ID` is not set yet) |

Commands are read between launch attempts, so the answer arrives within ~15 s while a run is
active (runs are back-to-back by default). Commands older than 15 minutes are ignored, and
messages from any chat other than `TELEGRAM_CHAT_ID` get no reply.

Setup:
1. Create a bot with **@BotFather**, save the token as the secret `TELEGRAM_BOT_TOKEN`.
2. Send `/start` to your bot. During the next run it replies with **your chat id** (the id is
   never written to the Actions log).
3. Save that number as the secret `TELEGRAM_CHAT_ID`. From the next run on, `/status` works and
   the success message is delivered.

When notified, connect with `ssh -i oci_ssh ubuntu@<PUBLIC_IP>`.

---

## Troubleshooting

| Log message | Meaning / fix |
|---|---|
| `out of capacity` | Normal. Keep it running. |
| `rate limited (429)` | Too many calls; the script backs off. Increase `RETRY_INTERVAL_SECONDS` if frequent. |
| `quota/service limit` | You already use your A1 quota (another instance?) or a size exceeds the limit. Check *Governance → Limits, Quotas and Usage*. |
| `HTTP 401 NotAuthenticated` | Wrong user/tenancy/fingerprint/key, or key not uploaded. |
| `HTTP 404 NotAuthorizedOrNotFound` | Wrong region, compartment or OCID, or missing IAM policy. |
| `No public subnet with an internet gateway` | Run the VCN wizard (step 3) or set `OCI_SUBNET_OCID`. |
| `No ARM64 image found` | Set `OCI_IMAGE_OCID` to an Ubuntu 24.04 aarch64 image OCID. |
| `still PROVISIONING after timeout` | Not a success; the next run re-checks the same instance. |
| `exists` status | An instance with that name is stopped; start it in the console or change `DISPLAY_NAME`. |

## Stopping the sniper safely
- **Actions → OCI A1 Sniper → ⋯ → Disable workflow** (or `gh workflow disable oci-sniper.yml`).
- Cancel a running job from its run page — at worst a launch already accepted by OCI continues;
  check the console and the next run will detect it by name.
- The sniper disables itself only after confirmed `RUNNING`. To run again: **Enable workflow**.

## Running the tests
```bash
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest -q
```
All OCI calls are mocked; no credentials needed. The workflow runs the tests before every attempt.

## Security
- Never commit keys — `.gitignore` blocks `.pem`, `oci_ssh*`, `.oci/`, `.env`.
- Every account-specific value is a **secret**; the script additionally redacts OCIDs, IPs,
  emails, fingerprints, AD prefixes, URLs, private keys and Telegram tokens from every log line.
- Instance details go only to notifications. No `pull_request` trigger, so forks never get secrets.
- Least privilege: the workflow token is read-only; only the final `disable` job gets `actions: write`.
- If something leaks: delete the API key in OCI and create a new one, revoke app passwords /
  bot tokens, update the secrets.

## Disclaimer
Uses only Oracle's official API and SDK; does not bypass quotas or limits. You are responsible for
complying with the Oracle Cloud and GitHub terms of service.
