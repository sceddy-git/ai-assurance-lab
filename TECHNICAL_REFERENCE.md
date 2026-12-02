# Technical Reference

Architecture and maintenance reference for the AI Assurance Lab app. For
running a lab session day-to-day, see [`PROCTOR_GUIDE.md`](./PROCTOR_GUIDE.md)
instead.

## Architecture

```
Student browser
      │  HTTPS (443)
      ▼
  Route 53 (ai.thousandeyeschannel.com, ALIAS → ALB)
      ▼
  Application Load Balancer (ai-assurance-lab-alb, public subnets, ACM/TLS)
      │  forwards → target group ai-assurance-lab-tg (port 443)
      ▼
  Auto Scaling Group (ai-assurance-lab-asg, min 1 / max 1 / desired 1,
  m6i.large, scales on ASG avg CPU target-tracking @ 55% but cannot grow
  past one instance — pod JSON is on local disk. Discovered fresh
  per-deploy by deploy.sh — do not hardcode an instance ID anywhere)
      │  (per instance)
      ▼
  Nginx (reverse proxy, Let's Encrypt TLS, 180s proxy timeouts)
      │  proxy_pass → 127.0.0.1:5000
      ▼
  Gunicorn (2 workers x 6 threads, 180s timeout) → Flask app (app.py)
      │
      ├── AWS Cognito ──────── login / user management (Hosted UI, OAuth2 code flow)
      ├── AWS DynamoDB ─────── encrypted per-user MCP credentials
      ├── AWS Secrets Manager ── app passwords / API keys (`ai-assurance-lab/app-secrets`)
      ├── AWS Bedrock ──────── Claude Haiku 5.5 chat; Sonnet 5.5 HTML artifacts
      ├── ThousandEyes MCP ─── https://api.thousandeyes.com/mcp   (hosted by Cisco)
      ├── Meraki MCP ───────── https://mcp.meraki.com/mcp         (hosted by Cisco)
      └── Splunk MCP ───────── user-supplied URL (local/tunneled or facilitator-hosted)
```

As of **2026-11-09** the app runs behind an Auto Scaling Group + Application
Load Balancer instead of a single named EC2 instance, so it can run multiple
concurrent classes on separate instances without one class's load affecting
another's. There is still no container runtime and no CI/CD build pipeline —
instances in the ASG run the same AMI/launch template and `git pull` the app
directly, same as the old single-instance setup; see `deploy.sh` for how a
deploy reaches every instance currently in the group.

The pre-ASG single EC2 instance (`i-09cdb070a8b829165`, with Elastic IP
`54.198.247.24`) was fully decommissioned on 2026-11-13: it had been left
running after the migration, orphaned from all traffic (DNS, the ALB target
group, and the ASG had already moved on without it). It was stopped and its
Elastic IP released; it is pending termination. **It is not part of the live
architecture and should not be referenced for any operational task.**

### Live infra reference

| Resource | Value |
|---|---|
| Domain | `ai.thousandeyeschannel.com` (Route 53 ALIAS A record → ALB, `EvaluateTargetHealth=true`) |
| Load balancer | `ai-assurance-lab-alb` (internet-facing ALB, listeners on 80 + 443) |
| Target group | `ai-assurance-lab-tg` (health check on port 443; members = current ASG instances) |
| Auto Scaling Group | `ai-assurance-lab-asg` (min 1 / max 1 / desired 1, launch template `ai-assurance-lab-lt`, instance type `m6i.large`, spans `us-east-1a/b/c`). Max is 1 while `agenticops/world.py` stores each pod as JSON on the instance disk. Raise max only after that state moves to a shared store. Target-tracking at 55% CPU is still attached; it cannot add a second instance while max is 1. |
| EC2 instance(s) | Discovered fresh per-deploy from the ASG — **do not hardcode an instance ID**; run `aws autoscaling describe-auto-scaling-groups --auto-scaling-group-names ai-assurance-lab-asg` (or just run `deploy.sh`, which does this automatically) to find the current one(s) |
| Security group | `sg-07f716a418f2fb83d` (`ai-assurance-lab-sg`) — inbound 80, 443 only. No port 22. |
| IAM instance profile | `EC2-SSM-Profile` → role `EC2-SSM-Role` (SSM Core + Bedrock invoke, DynamoDB CRUD, Cognito admin, Secrets Manager Get/Put on `ai-assurance-lab/app-secrets`) |
| Secrets Manager | `ai-assurance-lab/app-secrets` (`us-east-1`) — Flask `SECRET_KEY`, `ENCRYPTION_KEY`, `COGNITO_CLIENT_SECRET`, Splunk/Meraki/ServiceNow API credentials. Loaded at process start by `app_secrets.load_app_secrets()` when `APP_SECRETS_NAME` is set. Non-secret config stays in the instance `.env`. |
| Cognito User Pool | `us-east-1_wUyz157rN` |
| Cognito App Client | `24ou7s3h56i851ofdjmadbkklm` (`ai-assurance-lab-app`), Hosted UI enabled, callback `https://ai.thousandeyeschannel.com/auth/callback` |
| Cognito email sending | **SES** (`EmailSendingAccount=DEVELOPER`), source `thousandeyeschannel.com` (verified domain, DKIM/SPF green, production access, 50,000/day quota). Sender: `no-reply@thousandeyeschannel.com`, reply-to `sceddy@cisco.com`. Switched from the old `COGNITO_DEFAULT` mailer (50/day cap, unreliable — see "Email delivery" below) on 2026-09-01. |
| DynamoDB table | `AIAssuranceLab-UserMCPCredentials` (partition key `email`, `PAY_PER_REQUEST`) |
| DynamoDB table | `AIAssuranceLab-Classes` (partition key `class_id`, `PAY_PER_REQUEST`) — scheduled classes + QR join tokens, added 2026-09-22 for the class-scheduling feature |
| Bedrock model | Chat `CLAUDE_MODEL_ID=us.anthropic.claude-haiku-5-5`. HTML artifacts `CLAUDE_MODEL_ID_HTML=us.anthropic.claude-sonnet-5-5`. Final answer `CLAUDE_MODEL_ID_ANSWER` must equal `CLAUDE_MODEL_ID` (hybrid Sonnet rewrite is off; it was too slow). These three live in the instance `.env`. `deploy.sh` does not overwrite `.env`. Settings → System Status → Run workshop smoke prints the three ids and fails if the answer model differs. |
| App path on instance | `/home/ubuntu/ai-assurance-lab` |
| systemd service | `flask-app` (Gunicorn, `--workers 2 --threads 6 --worker-class gthread --timeout 180` — threads added 2026-09-27 so the ~40-student join burst and concurrent chat traffic aren't serialized behind only 2 request slots; see "Registration capacity" below) |
| Git remote | `https://github.com/sceddy-git/ai-assurance-lab` (branch `main`) |

No SSH key is usable for login (port 22 closed); all instance access is via
**AWS SSM** (`aws ssm send-command`, targeting whichever instance(s) the ASG
currently reports — see `deploy.sh`) or the web app's built-in admin routes.

### Email delivery (Cognito invite / password reset)

Two things had to be fixed on 2026-09-01 after a proctor got locked out:

1. **User creation no longer suppresses the invite email.** `app.py`'s
   `_create_cognito_student()` used to call `admin_create_user` with
   `MessageAction='SUPPRESS'` and a random temp password that was never
   shown to anyone. New accounts land in Cognito's `FORCE_CHANGE_PASSWORD`
   state, and **Cognito refuses "Forgot password" for accounts in that
   state** ("User password cannot be reset in the current state") — so a
   suppressed invite meant the account was permanently unreachable. Fixed by
   removing `MessageAction='SUPPRESS'` and adding
   `DesiredDeliveryMediums=['EMAIL']` so Cognito sends the real invite.
2. **Cognito's mailer was switched from `COGNITO_DEFAULT` to SES** (see
   table above) because the default mailer is low-volume/best-effort with no
   delivery guarantees and a 50/day cap.

Both the invite email and the password-reset code email were also given
custom templates so they include the login URL (`AdminCreateUserConfig.
InviteMessageTemplate` and `VerificationMessageTemplate` on the user pool —
these are **account config, not app code**, so they don't show up in git;
re-apply via `aws cognito-idp update-user-pool` if they ever need
recreating, e.g. after a `--email-configuration` update, which can silently
reset `AdminCreateUserConfig` back to null if it isn't included in that same
call):

```bash
aws cognito-idp update-user-pool --region us-east-1 \
  --user-pool-id us-east-1_wUyz157rN \
  --admin-create-user-config '{
    "AllowAdminCreateUserOnly": true,
    "InviteMessageTemplate": {
      "EmailSubject": "Your AI Assurance Lab account",
      "EmailMessage": "Welcome to the AI Assurance Lab!\n\nSign in here: https://ai.thousandeyeschannel.com/\n\nUsername: {username}\nTemporary password: {####}\n\nYou will be asked to set a new password on first login."
    }
  }'

aws cognito-idp update-user-pool --region us-east-1 \
  --user-pool-id us-east-1_wUyz157rN \
  --verification-message-template '{
    "DefaultEmailOption": "CONFIRM_WITH_CODE",
    "EmailSubject": "Your AI Assurance Lab password reset code",
    "EmailMessage": "Sign in here: https://ai.thousandeyeschannel.com/\n\nYour verification code is: {####}"
  }'
```

If a student reports a missing invite/reset email: check spam first (SES
delivery to `@cisco.com` has been confirmed working, but can be delayed a
few minutes); if it's truly missing, an admin can bypass email entirely with
`aws cognito-idp admin-set-user-password --permanent` to set a known
password directly.

## File layout (key files)

```
app.py                 Flask app: routes, auth, chat/tool-use loop, admin APIs
workshop_bridge.py     Workshop track, guide checkpoint phrases, role prompt, tool schemas
agenticops/
  gateway.py           Pod scope and tier policy in front of every workshop tool
  world.py             Per-pod JSON world (instance disk; ASG max is 1 because of this)
  mocks.py             ThousandEyes, Meraki, SD-WAN, and APM views of that world
  servicenow.py        Live ServiceNow Table API; Standard changes; resolution codes
  scenarios.py         Lab fault injection
dynamo_db.py           DynamoDB CRUD + per-service connectivity tests + class CRUD
mcp_client.py          Generic MCP client (Streamable HTTP) used for TE/Meraki/Splunk
thousandeyes_admin.py  ThousandEyes v7 Administrative REST API (org-admin token) -
                        create/delete Account Groups + users, for QR self-registration
crypto.py              Fernet encryption helpers for stored tokens
attachments.py         In-memory file upload processing (images/PDF/Excel) for chat
templates/
  lab.html             Main chat UI (Claude-style rendering, guide sidebar, attachments)
  credentials.html     Per-user credential management (TE, Meraki+OrgID, Splunk)
  guide.html           AI Day lab guide (iframe sidebar + pop-out tab)
  guide_ws1.html       AgenticOps workshop guide (Labs 1.1–2.3)
  admin_students.html  Student bulk/single add, list, delete-all, per-student disable/enable
  admin_classes.html   Class scheduling, QR code display, roster, class-wide disable/TE-cleanup
  admin_settings.html  Config, system status, logs, restart, git pull
  join.html            Public (no-auth) self-registration form for a class's QR link
ec2-setup.sh           One-time bootstrap script for a fresh EC2 instance
requirements.txt       Python deps (Flask, boto3, mcp SDK, pypdf, openpyxl, qrcode, etc.)
tests/test_workshop_contract.py
                       Offline gateway policy and ServiceNow adapter checks.
                       deploy.sh runs these before it touches an instance.
```

## How credentials are stored

Per user (`dynamo_db.py`), keyed by email:

| Field | Notes |
|---|---|
| `thousandeyes_token` | Fernet-encrypted |
| `meraki_token` | Fernet-encrypted |
| `meraki_org_id` | Plaintext (not a secret) — required by nearly every Meraki MCP tool call, injected into the Bedrock system prompt per-request so the model never has to ask for it |
| `splunk_mcp_url` | Plaintext — varies per student/facilitator |
| `splunk_token` | Fernet-encrypted, optional |
| `te_connected` / `meraki_connected` / `splunk_connected` | Cached bool from last "Test Connection" |
| `company` | Plaintext — collected on the public class-signup form (`/join/<token>`), optional for proctor-added students |
| `class_id` | Plaintext — which `AIAssuranceLab-Classes` row this student joined via QR, if any |
| `te_account_group_id` / `te_user_id` | Plaintext IDs (not secrets) of this student's auto-provisioned ThousandEyes Account Group + user, set by `thousandeyes_admin.py` on QR signup; cleared by the class's "Delete ThousandEyes Account Groups" action |
| `disabled` | Bool — mirrors whatever a proctor last did with Cognito `AdminDisableUser`/`AdminEnableUser`; display-only, Cognito itself is what actually blocks login |

Connectivity tests (`test_te_connectivity`, `test_meraki_connectivity`,
`test_splunk_connectivity`) work by actually calling `list_mcp_tools()` against
the real MCP server with the stored token — **not** a legacy REST endpoint —
so "Connected ✓" means the MCP server genuinely accepted the credential.

### Class scheduling data model (`AIAssuranceLab-Classes`)

| Field | Notes |
|---|---|
| `class_id` | Partition key, `secrets.token_hex(8)` |
| `name` / `location` / `class_date` | Plaintext, proctor-entered |
| `join_token` | `secrets.token_urlsafe(24)` — the unguessable part of the public `/join/<join_token>` URL encoded in the QR code |
| `status` | `scheduled` or `disabled` (set when a proctor clicks "Disable Class Access") |
| `created_by` / `created_at` / `updated_at` | Audit fields |

There's no foreign key from a class to its students — membership is looked
up by scanning `AIAssuranceLab-UserMCPCredentials` for matching `class_id`
(`list_credentials_by_class()` in `dynamo_db.py`). Fine at classroom scale
(dozens of classes, tens of students each); would need a GSI if this ever
needed to scale to thousands of rows.

### ThousandEyes auto-provisioning (`thousandeyes_admin.py`)

Separate from the per-student personal TE token used for MCP chat tool
calls. This module calls the **v7 Administrative REST API** directly
(`POST /account-groups`, `POST /users`, `DELETE /users/{id}`, `DELETE
/account-groups/{id}`) — the hosted MCP server's tool catalog has no
account/user-management tools at all, so this can't go through MCP.
Triggered only from the public `/api/join/<token>` handler in `app.py` when
a student self-registers via a class QR code, and from the class
"Delete ThousandEyes Account Groups" action; not used anywhere else.
Failures here are logged and surfaced as `te_provisioning: "failed"` (or
`"wrong_org"`) in the join response, but never block the underlying
Cognito account creation.

**Token source:** there is deliberately **no `THOUSANDEYES_ADMIN_TOKEN` env
var**. `app.py`'s `_get_te_admin_token()` fetches the super admin's
(`sceddy@cisco.com`) own personal ThousandEyes token straight out of
`AIAssuranceLab-UserMCPCredentials` — the same token they save on their own
Credentials page for chat MCP calls — and passes it into every
`thousandeyes_admin.py` function call explicitly. If they haven't saved
one, auto-provisioning is a no-op everywhere it's called.

**Hard org lock:** `thousandeyes_admin.REQUIRED_ORG_NAME = "AI-Powered
Network Observability Day"` is a hardcoded constant, not an env var, on
purpose — this must never be reconfigurable via `.env` or any UI field.
Every `provision_student()`/`deprovision_student()` call runs `_verify_org()`
first, which calls `GET /v7/account-groups` and checks the token's
`organizationName` against that exact string; any mismatch (or an
undeterminable org) raises `WrongOrganizationError` before anything is
created or deleted. `is_org_token(token)` is the non-raising version used
just to drive the `/admin/classes` "not configured" banner.

New user's default role (`DEFAULT_ROLE_NAME = "Account Admin"`, also
hardcoded) is scoped to just their own new Account Group — deliberately not
`"Organization Admin"`, which would grant access across the whole TE org.
Deletion order matters: a user's `loginAccountGroupId` must not point at a
group that's already gone, so `deprovision_student()` always deletes the
user before the account group.

## Chat request flow (`/api/chat` in `app.py`)

1. Load the user's decrypted credentials from DynamoDB.
2. For each configured service (TE, Meraki, Splunk), call `list_mcp_tools()`
   to discover live tools; build a combined tool list + a `tool_name → (mcp_url,
   token, require_token)` routing table. Splunk tools use `require_token=False`
   since some self-hosted servers don't enforce auth.
3. Build the system prompt via `_build_system_prompt()`:
   - injects the current UTC date/time (prevents the model guessing dates for
     "last 2 hours"-style relative queries)
   - injects the user's `meraki_org_id` if set
   - includes instructions to emit downloadable output as fenced ` ```html `
     blocks (the frontend adds Download/Preview buttons for these)
4. Run an agentic loop (capped at `MAX_TOOL_ITERATIONS`, currently 6) against
   Bedrock: on each `tool_use` block, route the call via `call_mcp_tool()` to
   the correct MCP server and feed the result back, until Claude returns a
   final text response.
5. If attachments were included (multipart request), `attachments.py` converts
   images to vision content blocks and extracts text from PDF/Excel/CSV before
   they're added to the message.

## Proctor accounts

`PROCTOR_EMAILS` (comma-separated, in `.env`) is the authoritative list of
proctor emails, but the app never reads it raw — always via `_is_proctor()` /
`_get_proctor_emails()` in `app.py`, which unconditionally add
`SUPER_ADMIN_EMAIL = 'sceddy@cisco.com'` (hardcoded constant, not
configurable) so the account owner can never be locked out or deleted even if
`.env` is misconfigured or emptied.

Routes: `GET /api/admin/proctors/list`, `POST /api/admin/proctors/add`,
`POST /api/admin/proctors/delete` (all proctor-gated). Add/delete both call
`_persist_proctor_emails()` (rewrites `.env` + updates `os.environ` for the
current worker) followed by `_restart_flask_service()` so all Gunicorn
workers pick up the change immediately, rather than requiring a manual
restart or waiting for the next deploy. `delete_all_students()` computes
`_get_proctor_emails()` fresh and skips any Cognito user whose email is in
that set — proctors are never deleted by "Delete All Students".

## Deploying a code change

There is **no CI/CD pipeline** — deployment is a manual git pull + restart,
either from the web app or via `deploy.sh`. Since the 2026-11-09 move to an
Auto Scaling Group, **never hardcode an instance ID for a deploy** — the ASG's
membership changes as it scales (1-3 instances), so a deploy has to reach
whichever instance(s) are currently `InService`.

**Via the web app** (simplest for a single instance, no AWS CLI needed): log
in as a proctor → `⚙️ Settings` → "Pull latest code from Git + restart". Note
this only reaches the instance serving that request — if the ASG has scaled
out to more than one instance, use `deploy.sh` instead so every instance gets
the update.

**Via `deploy.sh`** (preferred — reaches every ASG instance):

```bash
./deploy.sh
```

This discovers the ASG's current `InService` instances fresh from AWS, waits
for each to be SSM-Online, pushes `git pull` + a `py_compile` sanity check +
`systemctl restart flask-app` to all of them, and reports per-instance
success/failure plus a final health check against the live domain.

**Manually via SSM**, if you need to target the fleet by hand (e.g. to debug
one specific instance): first discover the current instance ID(s), then send
the command to them — do not reuse an instance ID from a previous session,
since the ASG may have replaced it:

```bash
# 1. Discover current ASG instance(s)
aws autoscaling describe-auto-scaling-groups \
  --auto-scaling-group-names ai-assurance-lab-asg --region us-east-1 \
  --query "AutoScalingGroups[0].Instances[?LifecycleState=='InService'].InstanceId" \
  --output text

# 2. Send the command to one of those instance IDs
aws ssm send-command --region us-east-1 \
  --instance-ids <INSTANCE_ID_FROM_STEP_1> \
  --document-name "AWS-RunShellScript" \
  --parameters 'commands=[
    "export HOME=/root",
    "git config --global --add safe.directory /home/ubuntu/ai-assurance-lab",
    "cd /home/ubuntu/ai-assurance-lab && git pull origin main",
    "systemctl restart flask-app",
    "sleep 2",
    "systemctl is-active flask-app"
  ]'
```

Then check the result with `aws ssm get-command-invocation --command-id <id>
--instance-id <INSTANCE_ID>`.

If `requirements.txt` changed, also run
`venv/bin/pip install -r requirements.txt` before the restart.

## Emergency access without the web UI

If Nginx/Flask is fully down and `/admin/settings` is unreachable, use SSM
directly (same credentials/permissions as above). As above, discover the
current ASG instance ID(s) first rather than assuming a fixed one:

```bash
# Discover current instance(s)
IIDS=$(aws autoscaling describe-auto-scaling-groups \
  --auto-scaling-group-names ai-assurance-lab-asg --region us-east-1 \
  --query "AutoScalingGroups[0].Instances[?LifecycleState=='InService'].InstanceId" \
  --output text)

# Check service status
aws ssm send-command --region us-east-1 --instance-ids $IIDS \
  --document-name "AWS-RunShellScript" \
  --parameters 'commands=["systemctl status flask-app --no-pager","systemctl status nginx --no-pager"]'

# Restart both
aws ssm send-command --region us-east-1 --instance-ids $IIDS \
  --document-name "AWS-RunShellScript" \
  --parameters 'commands=["systemctl restart flask-app","systemctl restart nginx"]'

# Tail logs
aws ssm send-command --region us-east-1 --instance-ids $IIDS \
  --document-name "AWS-RunShellScript" \
  --parameters 'commands=["journalctl -u flask-app -n 200 --no-pager"]'
```

Use `aws ssm get-command-invocation --command-id <id> --instance-id
<INSTANCE_ID>` to retrieve output after sending.

If the ALB/target group itself is the problem (e.g. all targets unhealthy),
check target health directly: `aws elbv2 describe-target-health --target-group-arn
arn:aws:elasticloadbalancing:us-east-1:004878717866:targetgroup/ai-assurance-lab-tg/bbea4ca2196cb6a2`.

## Known bugs found & fixed during verification (Sept 2026)

These were caught by an end-to-end pass through every lab guide prompt and are
already fixed on `main` / live:

1. **Admin `/admin/settings` system status 500** — `subprocess` calls to
   `systemctl`/`journalctl`/`git`/`sudo` used bare command names, which aren't
   on `PATH` inside gunicorn's restricted environment. Fixed by using absolute
   paths (`/usr/bin/systemctl`, etc.) in `app.py`.
2. **502 Bad Gateway on multi-tool chat turns** — default 30s gunicorn worker
   timeout was too short for multi-step Bedrock + MCP tool-use loops. Fixed by
   raising Gunicorn (`--timeout 180`) and Nginx (`proxy_*_timeout 180s`)
   timeouts. `ec2-setup.sh` updated to match for future instances.
3. **Claude fabricating dates** for relative time windows ("the last 2
   hours") because it had no ground truth for "now". Fixed by injecting the
   current UTC timestamp into the system prompt on every request
   (`_build_system_prompt()`).
4. **Meraki labs blocked** — Claude had no way to discover the required
   Organization ID and would either ask the user mid-conversation or guess
   wrong. Fixed by adding a `meraki_org_id` field to the Credentials page,
   stored per-user and injected into the system prompt.
5. **Class-join burst capacity for ~40 students** — two separate problems,
   both fixed 2026-09-27:
   - The public `/api/join/<token>` per-IP anti-bot rate limit
     (`_JOIN_RATE_LIMIT` in `app.py`) was 8 attempts/hour. Since it's keyed
     by IP and a whole classroom typically shares one public IP via
     Wi-Fi/NAT, a real cohort scanning the QR code within a few minutes of
     each other would start getting `429 Too many signup attempts` well
     before everyone got through. Raised to 100/hour — still meaningfully
     caps a bot hitting from one IP, but gives a full class (plus retries)
     real headroom.
   - Gunicorn was `--workers 2` with the default sync worker (only 2
     concurrent request slots for the *entire* app — join page + every
     logged-in student's chat traffic). Each join does several sequential
     network calls (Cognito, DynamoDB, up to ~4 ThousandEyes Admin API
     calls), so a burst of registrations would queue almost entirely
     behind those 2 slots. Since the box only has 2 vCPUs, more worker
     *processes* wouldn't add real parallelism — the work is I/O-bound
     (waiting on external APIs), not CPU-bound. Switched to
     `--worker-class gthread --threads 6` (2 processes × 6 threads = 12
     concurrent in-flight requests) so a 40-student burst drains in
     parallel instead of one-at-a-time, without needing a bigger instance.
   - DynamoDB tables are already `PAY_PER_REQUEST` (see table above) so
     they auto-scale with the write burst; no change needed there. SES is
     on a 50,000/day production quota, far above 40 invite emails.
6. **Per-chat-request thread leak causing repeated whole-service restarts
   during a busy live lab (2026-11-04)**. At the time, both
   `galileo_telemetry.new_logger()` and `splunk_ao_telemetry.new_logger()`
   created a brand-new SDK logger per chat request (`app.py`'s
   `/api/chat`), and the underlying
   OTLP/gRPC exporter each one spins up leaks background `libuv-worker` OS
   threads that are never torn down. A cron-based safety net already
   exists for exactly this class of problem — `thread_watchdog.sh` (not
   tracked in git; lives at `/usr/local/bin/thread-watchdog.sh` on the
   instance, run every 10 min via `/etc/cron.d`) restarts
   `flask-app.service` if any single gunicorn worker's thread count
   crosses 50. During a high-volume lab session it started firing every
   10-20 minutes, and because it restarts the *whole service*, every
   student got hit with a ~30-45s outage each time, not just whoever was
   on the leaking worker.
   - **Immediate mitigation applied live**: lowered gunicorn's
     `--max-requests` 300 → 100 (`--max-requests-jitter` 30 → 20) in
     `/etc/systemd/system/flask-app.service` (also not tracked in git -
     see note below). This makes gunicorn recycle individual *worker
     processes* proactively and one at a time (zero downtime - the other
     9 keep serving) well before any single worker's thread count nears
     the watchdog's 50-thread threshold, so the disruptive whole-service
     restarts should become rare again.
   - **Not yet done / real fix**: make `splunk_ao_telemetry.py` (Galileo
     was removed 2026-11-10) reuse one shared logger per worker process
     (set up once at startup, like `setup_metrics()` already does) instead
     of constructing a fresh one on every single chat request. That
     should eliminate the leak at the source rather than just recycling
     around it.
   - **Ops note**: neither `/etc/systemd/system/flask-app.service` nor
     `/usr/local/bin/thread-watchdog.sh` / its `/etc/cron.d` entry are
     tracked in this git repo - they only exist on the live EC2 instance.
     Any future reimage/redeploy of the instance needs to recreate the
     `--max-requests 100 --max-requests-jitter 20` gunicorn flags and the
     watchdog cron job from scratch, or restore them from an instance
     snapshot/backup.

## Token usage tracking, explainer trails, and per-lab feedback (Nov 2026)

Three related student-facing features, all added the same week:

- **Token budget tracking.** `STUDENT_TOKEN_BUDGET = 10_000_000` (soft limit,
  never enforced/blocking) in `app.py`. Each Bedrock `invoke_model` response's
  `usage.input_tokens`/`usage.output_tokens` are accumulated per-turn and
  persisted via `dynamo_db.record_token_usage()`, which does an atomic
  DynamoDB `ADD` update (no read-modify-write race) and returns the new
  running totals. `get_progress_summary()` surfaces a combined
  `total_tokens` field per student, used by both `/api/my-progress` (student
  sidebar badge) and `/api/admin/progress` (proctor dashboard "Tokens"
  column). Recording is best-effort — wrapped in try/except so a DynamoDB
  hiccup never breaks the chat response itself.
- **Explainer trails.** Each turn's reasoning text and tool calls are
  collected into a `turn_steps` list in `app.py` (one entry per reasoning
  block and per tool call, each capped via `_cap_tool_result_text()` to
  bound payload size) and returned in the `FINAL:` JSON payload as
  `"steps"`. `templates/lab.html`'s `buildStepsTrail()` renders these as
  collapsed `<details>` elements above the assistant's markdown response;
  steps are persisted in `localStorage` (`chatHistory_<email>`) so they
  survive a page reload.
- **Per-lab feedback nudge.** Originally fired only at each module's final
  checkpoint (`PROGRESS_FINAL_CHECKPOINTS`); generalized to fire once per
  *individual* lab checkpoint (excluding `_verify` connectivity-check
  checkpoints) via a `VERIFY_CHECKPOINT_RE` filter in `lab.html`'s
  `maybeShowFeedbackNudge()`. Reuses the pre-existing, fully generic
  `record_feedback()`/`get_all_feedback()` DynamoDB functions and
  `/api/feedback` route — no backend schema change was needed, only the
  frontend trigger condition. The proctor feedback table
  (`admin_progress.html`) gained a "Lab" column (`fmtCheckpointLabel()`)
  showing which specific lab each piece of feedback is about.

## Lab Guide docked layout (Nov 2026)

The Lab Guide sidebar (`guide.html`, rendered in an iframe) is docked to the
left of the chat by default (`localStorage['labGuideOpen']`, defaults open)
rather than a pop-out-only tab, with Session Info docked to the right. Two
CSS/layout gotchas worth knowing if this breaks again:

- `templates/lab.html`'s own `.container` rule must explicitly set
  `max-width: none; margin: 0; padding: 0;` — the shared `static/css/
  style.css` stylesheet defines a *same-named* generic `.container` utility
  class (`max-width:1200px; margin:0 auto; padding:0 20px`) that otherwise
  silently wins for any property `lab.html`'s own rule doesn't explicitly
  override, since both stylesheets target the same selector. If the chat
  area ever looks squeezed to the center of a wide screen again, check this
  collision first before touching flex ratios.
- `.header-content` intentionally keeps `max-width: 1400px; margin: 0 auto`
  so the header title/nav stay centered as a group, even though `.header`'s
  background and `.container`/`.main` below it span the full browser width.
- The guide panel is resizable via a custom `.guide-resize-handle` divider
  (not native CSS `resize: horizontal`) with width persisted in
  `localStorage['labGuideWidth']`, clamped to `260px`–`60vw`. While
  dragging, the guide iframe's `pointer-events` are set to `none` — without
  this, the cursor crossing into the iframe's own document stops the parent
  page's `mousemove` listener from firing, breaking the drag.

## Pre/post-event survey pages (not part of this app)

`https://ai.thousandeyeschannel.com/survey/pre` and `/survey/post` are
**static files served directly by nginx** (`/var/www/html/survey/pre.html`
and `post.html` on the EC2 instance), not Flask routes - `app.py` has no
`/survey` route at all. Like `thread_watchdog.sh`, these are placed on the
instance by hand and are **not** touched by `deploy.sh`/git-pull. Unlike
`thread_watchdog.sh`, they're now backed up in this repo under
`survey-forms/` (added 2026-11-11, previously had no backup anywhere) - see
`survey-forms/README.md` for the full picture: how the forms work, the
Power Automate webhook they submit to, and the critical "question order is
a contract with SharePoint's positional `field_N` columns" rule that must
be respected before editing anything beyond wording or the event dropdown's
option list.

## Adding a new MCP-backed service (e.g. a 4th tool)

Follow the Splunk pattern, since it's the "bring your own URL/token" template
(as opposed to TE/Meraki's fixed hosted URLs):

1. `dynamo_db.py`: add `save`/`get`/`delete` support for the new service's
   URL + optional token field.
2. `app.py`: add a branch in `/api/credentials/add` and `/api/credentials`
   (status), and add tool discovery + routing in `/api/chat` using
   `mcp_client.list_mcp_tools(url, token, require_token=...)`.
3. `templates/credentials.html`: add a new card with URL/token inputs.
4. `templates/guide.html`: document how to connect + a "Labs" section with
   prompts.
