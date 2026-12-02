# AI Assurance Lab

A web app for students to learn network troubleshooting with Claude AI, using
live MCP (Model Context Protocol) integrations to ThousandEyes, Meraki, and
(optionally) Splunk.

**Live at: https://ai.thousandeyeschannel.com**

- Running a lab session (adding students, credentials, troubleshooting)?
  → [`PROCTOR_GUIDE.md`](./PROCTOR_GUIDE.md)
- Working on the app / deploying a code change / architecture details?
  → [`TECHNICAL_REFERENCE.md`](./TECHNICAL_REFERENCE.md)

## Features

- Email-based login via AWS Cognito, each student manages their own
  encrypted API credentials — never shared, never sent to the frontend
- Claude via AWS Bedrock (chat: Haiku 5.5, HTML artifacts: Sonnet 5.5), with agentic multi-step tool use
- ThousandEyes and Meraki via Cisco's hosted MCP servers; Splunk via a
  user-supplied MCP server URL
- Collapsed "explainer" trail in chat — each tool call and reasoning step
  Claude takes is shown as a collapsible row above its final answer
- Per-student token usage tracking against a soft 10M-token budget (shown
  to students in the sidebar, and to proctors on the progress dashboard) —
  informational only, never blocks chat
- Progress checklist per module, an end-of-lab "did you enjoy this lab?"
  feedback nudge recorded to DynamoDB, and a post-event survey link
- File attachments (images, PDF, Excel/CSV) and downloadable HTML report
  generation in chat
- In-app lab guide, docked to the left of the chat with a drag-to-resize
  divider, plus a pop-out tab
- Proctor tools built into the app: bulk/single student add via CSV/Excel,
  system status, logs, restart, and git-pull-to-deploy — no AWS CLI needed
  day-to-day

## Local development

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # fill in Cognito, DynamoDB, encryption key, etc.
./START_DEV.sh          # or: python3 app.py
```

Visit `http://localhost:5000`. See `TECHNICAL_REFERENCE.md` for the full
architecture, environment variables, and how the production instance is
deployed and updated.

## Project layout

```
app.py                 Flask app: routes, auth, chat/tool-use loop, admin APIs
workshop_bridge.py     Workshop track, lab prompts, role prompt, Bedrock tool list
agenticops/            Gateway, per-pod world, domain mocks, ServiceNow Table API
dynamo_db.py           DynamoDB CRUD + per-service connectivity tests
mcp_client.py          MCP client (Streamable HTTP) for TE/Meraki/Splunk
crypto.py              Fernet encryption for stored tokens
attachments.py         In-memory file upload processing for chat
templates/             lab.html, guide_ws1.html, credentials.html, admin_*.html
tests/                 Offline gateway and ServiceNow adapter checks (run by deploy.sh)
ec2-setup.sh           One-time EC2 bootstrap script
```

Chat model ids (`CLAUDE_MODEL_ID`, `CLAUDE_MODEL_ID_HTML`, `CLAUDE_MODEL_ID_ANSWER`)
live in the instance `.env`, which a deploy does not overwrite. Keep
`CLAUDE_MODEL_ID` and `CLAUDE_MODEL_ID_ANSWER` on the same Haiku 5.5 id.
Settings → System Status → **Run workshop smoke** checks that, and that a
Standard change can be approved and closed and that both resolution codes
stick, before a class.

Resetting students between cohorts is done via the **Students** admin page in
the app (Delete All + bulk re-upload), not a CLI script — see
`PROCTOR_GUIDE.md`.
