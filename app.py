"""
AI Assurance Lab - Flask application with user-configurable MCP connectivity.
Each student manages their own encrypted API credentials for ThousandEyes and Meraki.
"""

import os
import json
import logging
import re
import secrets
import time

from dotenv import load_dotenv
from app_secrets import SECRET_KEYS, load_app_secrets, upsert_app_secrets

# START_DEV.sh does not export .env into the process. Production sets these
# via systemd EnvironmentFile, so load_dotenv() is a no-op there (it will
# not override variables already in the environment). Secrets Manager then
# overlays password/API-key keys when APP_SECRETS_NAME is set. basicConfig
# runs first so the loader's success/failure lines reach journald.
load_dotenv()
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
load_app_secrets()
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from datetime import datetime, timedelta, timezone
from functools import wraps
from typing import Dict, Optional
from urllib.parse import urlencode, parse_qs
from urllib.request import urlopen

from flask import Flask, render_template, session, request, redirect, url_for, jsonify, send_file, Response, stream_with_context, make_response
import sharepoint_survey
from flask_cors import CORS
import requests
import boto3
from botocore.config import Config as BotoConfig
import jwt
from jwt import PyJWKClient

from dynamo_db import (
    save_user_credentials,
    get_user_credentials,
    test_te_connectivity,
    test_meraki_connectivity,
    test_splunk_connectivity,
    update_connection_status,
    delete_user_credentials,
    record_lab_activity,
    record_token_usage,
    get_progress_summary,
    record_prospect,
    get_all_prospects,
    record_feedback,
    get_all_feedback,
    record_message_rating,
    get_all_message_ratings,
    set_disabled,
    clear_te_provisioning,
    list_credentials_by_class,
    create_class,
    get_class,
    get_class_by_join_token,
    list_classes,
    update_class_status,
    delete_class,
    allocate_pod,
    DynamoDBError
)
try:
    from workshop_bridge import (
        BEDROCK_TOOLS as WORKSHOP_BEDROCK_TOOLS,
        TRACK_LABELS,
        TRACK_TITLES,
        AGENTS,
        WS1_LAB_CHECKPOINTS,
        WS2_LAB_CHECKPOINTS,
        WS3_LAB_CHECKPOINTS,
        class_track,
        is_workshop,
        normalize_track,
        workshop_system_prompt,
        workshop_role_turns,
        call_workshop_tool,
        fire_scenario,
        reset_pod,
        start_student_lab,
        student_pod_status,
        normalize_agent,
    )
except Exception:
    logging.getLogger(__name__).exception(
        "workshop_bridge failed to import; workshops disabled, AI Day continues"
    )
    WORKSHOP_BEDROCK_TOOLS = []
    TRACK_LABELS = {"aiday": "AI Day", "ws1": "Workshop 1", "ws2": "Workshop 2", "ws3": "Workshop 3"}
    TRACK_TITLES = {
        "aiday": "AI Assurance Lab",
        "ws1": "AI assisted ops",
        "ws2": "AI Workflows",
        "ws3": "AI AgenticOps automation",
    }
    AGENTS = {
        "observer": {"tier": 0, "label": "Observer", "subtitle": "Tier 0 · read + incident create"},
        "tier1": {"tier": 1, "label": "Tier 1", "subtitle": "Tier 1 · tested runbook"},
        "netops": {"tier": 2, "label": "NetOps", "subtitle": "Tier 2 · writes in this pod"},
    }
    WS1_LAB_CHECKPOINTS = {}
    WS2_LAB_CHECKPOINTS = {}
    WS3_LAB_CHECKPOINTS = {}

    def class_track(cls=None):
        return "aiday"

    def is_workshop(track=None):
        return False

    def normalize_track(raw=None):
        return "aiday"

    def workshop_system_prompt(*a, **k):
        return ""

    def workshop_role_turns(*a, **k):
        return []

    def call_workshop_tool(*a, **k):
        raise RuntimeError("workshops unavailable")

    def fire_scenario(*a, **k):
        raise RuntimeError("workshops unavailable")

    def reset_pod(*a, **k):
        raise RuntimeError("workshops unavailable")

    def start_student_lab(*a, **k):
        raise RuntimeError("workshops unavailable")

    def student_pod_status(*a, **k):
        raise RuntimeError("workshops unavailable")

    def normalize_agent(raw=None):
        return "observer"

from crypto import EncryptionError
from mcp_client import (
    list_mcp_tools,
    call_mcp_tool,
    MCPClientError,
    THOUSANDEYES_MCP_URL,
    MERAKI_MCP_URL
)
from attachments import process_uploaded_files, AttachmentError, MAX_FILES, MAX_FILE_BYTES
import splunk_ao_telemetry
import thousandeyes_admin

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# Initialize Flask app
app = Flask(__name__)

_secret_key = os.getenv('SECRET_KEY')
if not _secret_key:
    # Failing fast here is deliberate: a silent hardcoded fallback would let
    # anyone who reads the (public) source code forge session cookies for
    # any account, including proctors, if SECRET_KEY were ever unset.
    raise RuntimeError(
        "SECRET_KEY environment variable is required and must not be empty. "
        "Refusing to start with an insecure default."
    )
app.secret_key = _secret_key

# Cap total request size well above MAX_FILES * MAX_FILE_BYTES to leave room
# for form fields/history, while still bounding worst-case memory/DoS exposure.
app.config['MAX_CONTENT_LENGTH'] = (MAX_FILES * MAX_FILE_BYTES) + (2 * 1024 * 1024)

# Session cookie hardening: the app is HTTPS-only (Nginx redirects http->https),
# cookies never need to leave this origin, and no page needs JS access to the
# cookie - so lock all three flags down explicitly rather than relying on
# framework defaults, which vary by Flask version and aren't guaranteed Secure.
app.config['SESSION_COOKIE_SECURE'] = True
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'

# This app isn't a public cross-origin API - every request comes from this
# app's own pages. Restrict CORS to the app's own origin instead of the
# flask_cors default of allowing any origin.
CORS(app, origins=[os.getenv('APP_URL', '')], supports_credentials=True)

HTML_OUTPUT_SYSTEM_PROMPT = (
    "When the user asks you to generate a report, document, dashboard, or any kind of "
    "downloadable output, produce a complete, valid, self-contained HTML document "
    "(inline <style>, no external resources or network requests) inside a single "
    "```html fenced code block. The user's chat interface will automatically offer "
    "a download button for any ```html code block you return, so prefer this format "
    "whenever the user wants something they can save or share, rather than only "
    "describing it in prose.\n\n"
    "If that output is a multi-slide deck or carousel with JS-driven navigation "
    "(Next/Previous buttons, arrow keys), never combine `overflow-x: auto` + "
    "`scroll-snap-type` on the same element that your JS also applies "
    "`transform: translateX(...)` to for slide-switching - confirmed via a real "
    "session (2026-11-09) to render slide 1 correctly but go visibly blank on "
    "every subsequent slide, because translating an `overflow:auto` element "
    "moves its entire clipped viewport off-screen while its internal scroll "
    "position never changes from 0. Pick exactly one navigation mechanism: "
    "either (a) set `overflow-x: hidden` on the slide-track element and drive "
    "slides purely via the JS transform, or (b) drop the transform entirely and "
    "call `container.scrollTo({left: offset, behavior: 'smooth'})` to drive "
    "native scroll-snap. Test mentally that clicking 'Next' from slide 1 would "
    "actually reveal slide 2's content, not an empty background."
)


# ============================================================================
# Lab Progress Tracking
#
# There's no explicit "mark step complete" button in the guide - students just
# copy/paste prompts into chat. So progress is inferred from two signals per
# chat message: (1) which MCP module(s) actually had a tool called this turn,
# and (2) whether the message text contains one of the guide's fixed
# instructional prompts (students may edit bracketed placeholders like
# [PROSPECT] but the surrounding instructional text is otherwise unchanged).
# This is best-effort signal for proctors, not a strict completion gate.
# ============================================================================
# NOTE on keeping this in sync: these phrases are matched verbatim (lowercased,
# whitespace-collapsed) against the fixed prompts in templates/guide.html.
# Whenever the guide's prompt wording changes, these must be updated too, or
# the checkpoint silently stops firing - this whole dict drifted badly out of
# sync with the guide in a prior rewrite (wrong lab counts, renamed labs,
# "organisation" vs "organization" spelling, etc.) before being corrected here
# on 2026-11-06. Prefer short, distinctive substrings from the middle of a
# prompt (less likely to be hand-edited by a student) over the whole prompt.
# 'tier' is 'core' (everyone should reach this) or 'stretch' (great if there's
# time, but nothing later depends on it) - added 2026-11-09 after real class
# data showed median completion was 0 labs and nothing past roughly lab 2 of
# either required module was ever reached by any student across 92 accounts /
# 6 classes. Mirrors the "Core"/"Stretch" badges now shown in guide.html and
# drives the /api/my-progress checklist so students see an honest, achievable
# goal instead of an implied "finish all 13" expectation.
LAB_CHECKPOINTS = {
    'te_verify': {'module': 'te', 'label': 'Verify connection', 'tier': 'core', 'phrases': [
        'what thousandeyes mcp tools are available',
    ]},
    'te_lab1': {'module': 'te', 'label': 'Lab 1: Prospect Demo', 'tier': 'core', 'phrases': [
        'results for domain',
        'should have their first results now',
        'write a professional customer-facing performance report',
    ]},
    'te_lab2': {'module': 'te', 'label': 'Lab 2: The Outage Call', 'tier': 'core', 'phrases': [
        'alerts in the last 7 days (both triggered and cleared)',
        "walk me through it like you'd walk a customer through it",
        'what would a probable fault domain and troubleshooting path look like',
        'is our stuff okay right now',
    ]},
    'te_lab3': {'module': 'te', 'label': 'Lab 3: Proving the SLA', 'tier': 'stretch', 'phrases': [
        'pull results for those test ids since they were created',
        'call out anything that dropped below a 99.5% uptime sla',
        "paste into an email to the customer's it director",
    ]},
    'te_lab4': {'module': 'te', 'label': "Lab 4: Catching It Before They Do", 'tier': 'stretch', 'phrases': [
        'analyze those tests for metric anomalies in the time since they were created',
        'show me the path visualization: every network hop from our agent to their host',
        'run a fresh agent-to-server instant test against it from a different cloud agent',
    ]},
    'te_lab5': {'module': 'te', 'label': 'Lab 5: The Story', 'tier': 'stretch', 'phrases': [
        "pull together everything from this session on my customer's",
        'what\'s the one number or finding from this whole session',
    ]},
    'meraki_verify': {'module': 'meraki', 'label': 'Verify connection', 'tier': 'core', 'phrases': [
        'what meraki mcp tools are available',
    ]},
    'meraki_lab1': {'module': 'meraki', 'label': 'Lab 1: Meet the Network', 'tier': 'core', 'phrases': [
        'health snapshot of my meraki organization',
        'draw me a physical diagram of my',
        'any showing errors, drops, or a duplex mismatch',
    ]},
    'meraki_lab2': {'module': 'meraki', 'label': 'Lab 2: The Trouble Ticket', 'tier': 'core', 'phrases': [
        'pull wireless connection stats and failed-connection history',
        'what does that distinction suggest about root cause',
        'this is the trouble ticket writeup',
    ]},
    'meraki_lab3': {'module': 'meraki', 'label': 'Lab 3: The Risk Review', 'tier': 'stretch', 'phrases': [
        'flag any that allow unrestricted inbound traffic from 0.0.0.0/0',
        'conduct a full security audit of my meraki organization',
    ]},
    'meraki_lab4': {'module': 'meraki', 'label': "Lab 4: Proving It's Fixed", 'tier': 'stretch', 'phrases': [
        'draw a performance dashboard for my network',
        'show the top 10 bandwidth consumers this week',
        'identify co-channel interference and suggest changes',
    ]},
    'meraki_lab5': {'module': 'meraki', 'label': 'Lab 5: The Handoff', 'tier': 'stretch', 'phrases': [
        'is 802.11r fast roaming enabled on my aps',
        'generate a configuration audit of my',
    ]},
    'meraki_lab6': {'module': 'meraki', 'label': 'Lab 6: The Story', 'tier': 'stretch', 'phrases': [
        "pull together everything from this session on this customer's multi-site deployment",
        "make the strongest case for expanding this engagement",
    ]},
    # Splunk Part A (Labs 1-3) runs entirely inside Splunk's own native AI
    # Assistant UI, not this app's chat - those prompts never reach our
    # /api/chat handler at all, so they can never be detected here by design
    # (not a bug to fix). Only Part B's two exercises go through our chat.
    # Splunk as a whole is already bonus/optional (see REQUIRED_CHECKPOINTS
    # below), so both its checkpoints are 'stretch'.
    'splunk_pci': {'module': 'splunk', 'label': 'Part B: PCI compliance investigation', 'tier': 'stretch', 'phrases': [
        'list and document all of the log data available in splunk',
        'write a 500-word paragraph in report format explaining the findings about pci compliance',
    ]},
    'splunk_cloudspend': {'module': 'splunk', 'label': 'Part B (bonus): Multi-cloud spend analysis', 'tier': 'stretch', 'phrases': [
        'break down the spend on a day-by-day basis for each of gcp, aws and azure',
    ]},
}

# The checkpoints proctors care about for an overall completion percentage -
# Splunk is bonus/optional content and deliberately excluded from this.
REQUIRED_CHECKPOINTS = [cid for cid, c in LAB_CHECKPOINTS.items() if c['module'] in ('te', 'meraki')]


def _detect_lab_checkpoints(user_message: str, track: str = "aiday") -> set:
    """Return the set of lab checkpoint IDs whose COMPLETION phrase appears
    in this chat message (case-insensitive, whitespace-normalized).

    Each checkpoint's `phrases` list is the ORDERED sequence of that lab's
    successive guide prompts (first prompt, middle prompt(s), final
    deliverable prompt) - not interchangeable synonyms for "touched this
    lab". Only the LAST phrase in the list marks the lab as actually done;
    matching on any earlier phrase (fixed 2026-11-11) caused both the
    progress checklist and the end-of-lab feedback nudge to fire as soon as
    a student sent the lab's FIRST prompt, rather than its last."""
    if not user_message:
        return set()
    normalized = ' '.join(user_message.lower().split())
    matched = set()
    for checkpoint_id, checkpoint in _checkpoints_for_track(track).items():
        phrases = checkpoint.get('phrases') or []
        if not phrases:
            continue
        completion_phrase = phrases[-1]
        if completion_phrase in normalized:
            matched.add(checkpoint_id)
    return matched


# Matches the guide's LAB 1 "Prospect Demo" prompt so we can pull out the
# real company/prospect name a student researched on ServiceFinder. Proctors
# want this list for sales follow-up and to see what real-world domains
# people are practicing on.
#
# Two patterns, tried in order:
#   1. Current guide wording (Step 4, "Generate the customer report"):
#      "...write a professional customer-facing performance report for
#      [PROSPECT] with: 1) Executive summary..." - the name sits between
#      "report for" and "with:", since the Step 1-2 prompts no longer name
#      the prospect in text at all (students attach a ServiceFinder
#      screenshot instead - see _extract_prospect_info's docstring).
#   2. Older guide wording (kept for backward compatibility with students
#      referencing a cached/printed copy of a previous guide revision):
#      "...for a prospect called [PROSPECT]."
_PROSPECT_NAME_RE = re.compile(
    r'(?:customer-facing\s+)?(?:performance\s+)?report for\s+([^\n,:]{2,80}?)\s+with\b'
    r'|prospect (?:called|named)\s+([^\n.,]{2,80})',
    re.IGNORECASE,
)
# Loose URL/domain matcher for the block of URLs students paste under the
# same prompt (one per line, may or may not include a scheme).
_URL_RE = re.compile(r'\b(?:https?://)?(?:www\.)?[a-zA-Z0-9][a-zA-Z0-9-]*(?:\.[a-zA-Z0-9-]+)+(?:/[^\s,]*)?\b')


def _extract_prospect_info(user_message: str) -> Optional[dict]:
    """If this message is (or contains) the LAB 1 ServiceFinder prompt, pull
    out the prospect/company name and the list of URLs the student pasted.
    Returns None if no prospect name is found."""
    if not user_message:
        return None
    name_match = _PROSPECT_NAME_RE.search(user_message)
    if not name_match:
        return None
    # Group 1 = current "report for X with:" wording, group 2 = older
    # "prospect called/named X" wording - exactly one will be populated
    # depending on which alternative matched.
    name = (name_match.group(1) or name_match.group(2) or '').strip().strip('*_"\'')
    if not name:
        return None

    _URL_STOPWORDS = {'e.g', 'i.e', 'etc', 'vs', 'a.m', 'p.m'}
    urls = []
    for m in _URL_RE.finditer(user_message):
        candidate = m.group(0).strip().rstrip('.')
        # Skip obvious false positives: abbreviations like "e.g.", the
        # prospect name itself if it happens to look domain-like, and
        # anything too short to plausibly be a real domain.
        if len(candidate) < 5 or candidate.lower() in _URL_STOPWORDS:
            continue
        if candidate.lower() == name.lower():
            continue
        if candidate not in urls:
            urls.append(candidate)
        if len(urls) >= 15:
            break

    return {"name": name[:120], "urls": urls}


# LAB 1 Step 2's prompt text never names the prospect at all anymore - the
# company/domain is only visible inside the ServiceFinder screenshot the
# student attaches. Detected by this substring (stable across minor prompt
# wording tweaks since it's the one fixed phrase describing the screenshot
# itself, not the task instructions around it).
_LAB1_SCREENSHOT_PHRASE = 'results for domain'


def _extract_prospect_domain_from_screenshot(image_block: dict) -> Optional[dict]:
    """Ask Claude to read the prospect's primary domain directly off a
    ServiceFinder "Results for domain" screenshot (LAB 1 Step 2).

    This is a separate, isolated, single-turn Bedrock call (no tools, no
    conversation history, tiny max_tokens) - deliberately not reusing the
    student's real chat-loop `messages`/`available_tools`, so a slow or
    malformed response here can never block, corrupt, or get mixed into the
    actual lab response the student sees. Any failure just means no
    prospect gets recorded for this turn - it never surfaces as a chat
    error.

    Returns {"name": <domain>, "urls": []} on success, or None if no
    domain-like text could be confidently read off the image.
    """
    try:
        request_body = {
            "anthropic_version": "bedrock-2023-05-31",
            "max_tokens": 50,
            "messages": [{
                "role": "user",
                "content": [
                    image_block,
                    {"type": "text", "text": (
                        'This is a screenshot from a network research tool showing a '
                        '"Results for domain" list - every tile is a hostname belonging '
                        "to one company/customer that was searched. Reply with ONLY that "
                        "company's primary registrable domain (e.g. example.com), lowercase, "
                        "nothing else - no explanation, no punctuation. If you cannot "
                        "confidently tell, reply with exactly: unknown"
                    )}
                ]
            }]
        }
        response = bedrock_client.invoke_model(
            modelId=CLAUDE_MODEL_ID,
            body=json.dumps(request_body)
        )
        result = json.loads(response['body'].read())
        text = ''.join(
            block.get('text', '') for block in result.get('content', [])
            if block.get('type') == 'text'
        ).strip().strip('.').lower()

        # Sanity check it actually looks like a bare domain, not a refusal/
        # explanation/sentence the model produced despite the instruction.
        if text == 'unknown' or not re.match(r'^[a-z0-9][a-z0-9.-]*\.[a-z]{2,}$', text):
            return None
        return {"name": text, "urls": []}
    except Exception as e:
        logger.warning(f"Screenshot prospect-domain extraction failed: {e}")
        return None


# ----------------------------------------------------------------------
# Bedrock context-window safety net.
#
# Claude Haiku 5.5 on Bedrock has a 200K-token context window. A few MCP
# tools (mainly Meraki's bulk client/device listings and ThousandEyes'
# detailed test results) can return 80K-300K+ tokens' worth of raw JSON
# in a single tool_result. That result then gets echoed straight back
# into `messages` and sent to Bedrock again on the very next iteration
# (and, since the frontend re-sends the full conversation history on
# every subsequent chat turn too, it stays there for the rest of the
# session unless trimmed) - so one big tool call can push a request over
# the limit immediately, or several medium ones can push it over a few
# turns later. Bedrock then raises "ValidationException: prompt is too
# long", which without this safety net just fails the whole chat turn
# with a generic 500 ("Failed to invoke AI model") and no way to recover
# except starting a brand new conversation.
#
# Two independent caps below close this off: each individual tool result
# is capped before it's ever added to `messages` (bounds one big call),
# and the full message list is capped by total size right before every
# Bedrock call (bounds slow growth across turns/iterations). Both trim
# from the middle/oldest content, never the current user message.
# ----------------------------------------------------------------------
MAX_TOOL_RESULT_CHARS = 30_000
MAX_TOTAL_MESSAGE_CHARS = 350_000

# Soft per-student token budget for the whole lab, used to drive the
# usage badge in lab.html (warns as a student approaches it; never blocks
# chat - see dynamo_db.record_token_usage). Sized from real lab-day data
# (2026-10-13): the heaviest real student session used ~5M tokens across a
# full ~4 hour run-through, so 10M gives comfortable headroom above that.
STUDENT_TOKEN_BUDGET = 10_000_000


def _cap_tool_result_text(text: str, max_chars: int = MAX_TOOL_RESULT_CHARS) -> str:
    """Truncate one tool result's text before it's ever sent to Claude.
    Keeps the front (most tool APIs put summary/first-page data first) and
    a small tail, so Claude can still see there's more data available
    rather than silently getting a half-cut JSON blob."""
    if len(text) <= max_chars:
        return text
    head = text[: max_chars - 400]
    tail = text[-300:]
    omitted = len(text) - len(head) - len(tail)
    return (
        f"{head}\n"
        f"... [TRUNCATED: {omitted:,} characters omitted - this tool result was too large "
        f"to send in full. Ask a more specific/narrower question (fewer devices, a shorter "
        f"time window, or one network at a time) to see the rest.] ...\n"
        f"{tail}"
    )


def _cap_messages_for_bedrock(messages: list, max_total_chars: int = MAX_TOTAL_MESSAGE_CHARS) -> list:
    """Keep the total serialized size of `messages` under budget right
    before every Bedrock call, dropping the OLDEST messages first. Always
    keeps at least the most recent user turn, even if that alone is over
    budget (Bedrock's own error is a clearer signal at that point than us
    silently deleting the user's actual question)."""
    try:
        sizes = [len(json.dumps(m.get('content'), default=str)) for m in messages]
    except Exception:
        return messages
    total = sum(sizes)
    if total <= max_total_chars or len(messages) <= 1:
        return messages
    start = 0
    while total > max_total_chars and start < len(messages) - 1:
        total -= sizes[start]
        start += 1
    if start == 0:
        return messages
    logger.warning(
        f"Trimmed {start} oldest message(s) from a Bedrock request to stay under "
        f"the context safety budget ({max_total_chars:,} chars)"
    )
    return messages[start:]


# Bounded pool for calls to the Splunk AO observability SDK, which makes its
# own HTTP requests outside our control and doesn't expose a reliable
# timeout knob. Found 2026-10-13: the chat wall-clock budget only guards the
# tool-calling loop, not these start/conclude/flush calls made just before
# and after it - a slow Splunk AO backend could still hang a request past
# nginx's proxy timeout with zero visibility (no exception,
# no log line, just a silent 504). Running each call in a worker thread and
# giving up after TELEMETRY_CALL_TIMEOUT_SECONDS converts that failure mode
# into "telemetry for this one message is missing" - which is invisible to
# the student - rather than "the whole chat response never arrives."
TELEMETRY_CALL_TIMEOUT_SECONDS = 8


def _run_with_timeout(fn, timeout_seconds, default, *args, executor=None, **kwargs):
    """Run fn(*args, **kwargs) in a worker thread, returning `default` if it
    doesn't finish within timeout_seconds or raises. Never raises itself -
    telemetry must never be the reason a chat response fails or hangs.

    executor: which ThreadPoolExecutor to submit to. Must default to None/a
    module-level pool only for *standalone* one-off calls (e.g. setup_metrics()
    at startup) that don't need to share SDK state with anything else. Any
    sequence of calls that belong to the same Splunk AO trace MUST share one
    single-worker executor (see new_ao_telemetry_pool() below) - see its
    docstring for why."""
    pool = executor or _default_telemetry_executor
    try:
        future = pool.submit(fn, *args, **kwargs)
        return future.result(timeout=timeout_seconds)
    except FutureTimeoutError:
        logger.warning(f"{getattr(fn, '__name__', fn)} exceeded {timeout_seconds}s timeout, continuing without it")
        return default
    except Exception as e:
        logger.warning(f"{getattr(fn, '__name__', fn)} failed: {e}")
        return default


_default_telemetry_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="telemetry")


def new_ao_telemetry_pool():
    """One single-worker ThreadPoolExecutor per chat request, used for every
    Splunk AO call in that request's trace (start_trace, add_llm_span,
    add_tool_span, conclude_and_flush).

    Found 2026-11-10 (after the 2026-10-13 fix above still didn't restore
    token/cost data): Splunk AO's SDK (splunk_ao/decorator.py) tracks the
    "current trace"/span stack using contextvars.ContextVar, e.g.
    _trace_context, _span_stack_context. ContextVars are per-OS-thread (not
    shared across threads the way they are across async tasks on one
    thread) - a value set in one thread is invisible in another. The
    original 8s-timeout fix ran start_trace()/conclude_and_flush() through a
    *shared, 4-worker* _telemetry_executor, while add_llm_span()/
    add_tool_span() were called directly on the main gunicorn request
    thread. So start_trace()'s ContextVar updates landed on whichever of 4
    worker threads happened to run it - a thread add_llm_span() never
    touches - and add_llm_span() silently created a parentless, orphaned
    span with no trace to attach to (no exception; the call "succeeds" and
    even returns token counts, just with has_children/is_complete never set
    on the actual trace). Confirmed live via get_spans(): every post-Oct-13
    trace had 0 child spans despite add_llm_span() logging success.

    Fix: every telemetry call for one request must run on the exact same
    OS thread, so the ContextVars start_trace() sets are the same ones
    add_llm_span()/conclude_and_flush() see. A single-worker executor
    guarantees that (one worker thread processes everything submitted to it,
    strictly in submission order), while still giving each individual call
    its own bounded timeout via _run_with_timeout(..., executor=this_pool).

    Caller must shut this down (shutdown(wait=False) is fine - we don't care
    about a slow Splunk call finishing late in an abandoned thread, only
    that it doesn't block *this* request) once the chat response is sent."""
    return ThreadPoolExecutor(max_workers=1, thread_name_prefix="ao-telemetry")


def _workshops_enabled() -> bool:
    """Kill switch. Default off so a production git-pull cannot send AI Day
    traffic through mocks unless someone explicitly sets WORKSHOP_ENABLED."""
    return os.getenv("WORKSHOP_ENABLED", "").strip().lower() in ("1", "true", "yes", "on")


# Proctors preview a workshop without joining a student QR. Pod 99 is
# reserved for that preview so Fire on a real class never touches it.
PROCTOR_PREVIEW_POD = 99
_PROCTOR_TRACK_SESSION_KEY = "proctor_track"
_WORKSHOP_AGENT_SESSION_KEY = "workshop_agent"


def _workshop_agent() -> str:
    """Observer (tier 0) or NetOps (tier 2). Students switch this themselves."""
    return normalize_agent(session.get(_WORKSHOP_AGENT_SESSION_KEY))


def _proctor_track_override():
    """Session track override for proctors. None for students or if unset."""
    email = session.get("user_email") or ""
    if not _is_proctor(email):
        return None
    raw = session.get(_PROCTOR_TRACK_SESSION_KEY)
    if not raw:
        return None
    track = normalize_track(raw)
    if is_workshop(track) and not _workshops_enabled():
        return None
    return track


def _workshop_context(credentials):
    """Return (use_mocks, track, pod). Missing track is aiday. Any error
    fails closed to AI Day so a workshop bug cannot take down /api/chat."""
    try:
        override = _proctor_track_override()
        if override is not None:
            if not is_workshop(override) or not _workshops_enabled():
                return False, override, None
            return True, override, PROCTOR_PREVIEW_POD
        class_id = credentials.get("class_id")
        if not class_id:
            return False, "aiday", None
        cls = get_class(class_id)
        track = class_track(cls)
        if not is_workshop(track):
            return False, track, None
        if not _workshops_enabled():
            return False, track, None
        pod = credentials.get("pod")
        if not pod:
            logger.error("Workshop class %s has student without a pod; refusing tools", class_id)
            return False, track, None
        return True, track, int(pod)
    except Exception:
        logger.exception("Workshop context failed; falling back to AI Day routing")
        return False, "aiday", None


def _student_track_and_pod(email=None):
    """Class track and pod for the logged-in student. Missing class is AI Day.
    Proctors may override via session without changing their roster row."""
    try:
        override = _proctor_track_override()
        if override is not None:
            pod = PROCTOR_PREVIEW_POD if is_workshop(override) else None
            return override, pod
        email = email or session.get("user_email")
        if not email:
            return "aiday", None
        credentials = get_user_credentials(email) or {}
        class_id = credentials.get("class_id")
        track = class_track(get_class(class_id)) if class_id else "aiday"
        pod = credentials.get("pod")
        return track, int(pod) if pod is not None else None
    except Exception:
        logger.exception("Could not resolve student track; defaulting to AI Day")
        return "aiday", None


def _checkpoints_for_track(track: str):
    t = normalize_track(track)
    if t == "ws1":
        return WS1_LAB_CHECKPOINTS
    if t == "ws2":
        return WS2_LAB_CHECKPOINTS
    if t == "ws3":
        return WS3_LAB_CHECKPOINTS
    return LAB_CHECKPOINTS


def _build_system_prompt(meraki_org_id=None):
    """Build the system prompt, including the real current date/time.

    Without this, the model has no way to know "now" and will guess a date from
    its training data when reasoning about relative time windows (e.g. "the last
    2 hours"), which can silently produce the wrong absolute timestamps for tool
    calls and mislead users in the response text.
    """
    now_utc = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')
    prompt = (
        f"The current date and time is {now_utc}. Use this as \"now\" whenever you "
        "need to reason about or compute relative time windows (e.g. \"the last 2 "
        "hours\", \"today\", \"this week\") for tool calls or in your response. "
        "Do not guess or infer the date from any other source.\n\n"
        + HTML_OUTPUT_SYSTEM_PROMPT
    )
    if meraki_org_id:
        prompt += (
            f"\n\nThe user's Meraki Organization ID is {meraki_org_id}. Use it "
            "automatically for any Meraki tool call that requires an organization "
            "ID (e.g. via execute_api parameters) - never ask the user for it."
        )
    prompt += (
        "\n\nTwo ThousandEyes tool-usage pitfalls observed repeatedly in real "
        "lab sessions (check these before calling the tool, not after it errors):\n"
        "1. get_network_app_synthetics_metrics' aggregation_type only accepts "
        "MAXIMUM, MINIMUM, MEAN, MEDIAN, or STDDEV - never SUM. If you need a "
        "total, request MEAN or another valid aggregation and compute the sum "
        "yourself from the raw values, or sum per-test MEAN values across tests.\n"
        "2. create_synthetic_test / create_and_run_instant_test page-load tests "
        "require an agent with BrowserBot installed. Not every Cloud/Enterprise "
        "agent has it. Before creating a page-load test, prefer an agent you've "
        "already confirmed works (e.g. one list_cloud_enterprise_agents shows as "
        "a Cloud Agent, which generally support BrowserBot) rather than guessing "
        "by name or geography alone, to avoid an avoidable 400 error and retry.\n\n"
        "A Meraki tool-usage pitfall observed repeatedly in real lab sessions "
        "(about a quarter of all execute_api calls fail on this): execute_api "
        "needs the exact parameter names/shape for the specific Meraki API "
        "capability you're calling, and guessing them from the capability_id "
        "name alone frequently returns 'Invalid parameters for <capability_id>'. "
        "Always call semantic_search for a capability first (even one you've "
        "used earlier in this same conversation) to confirm its exact required "
        "parameters before calling execute_api with it, rather than reusing a "
        "remembered shape from a different capability.\n\n"
        "A Splunk SPL pitfall observed in real lab sessions: writing "
        "extract/stats/rex commands against field names or formats you haven't "
        "confirmed exist in this data (e.g. a wildcard rename that doesn't match "
        "the source field, or a transform that assumes a log format this index "
        "doesn't use) reliably produces a SPL parse error. Before writing SPL "
        "that references specific fields, confirm those fields actually exist "
        "via splunk_get_metadata (or a quick exploratory search) rather than "
        "assuming a common/textbook field name or log format."
    )
    return prompt


def _call_mcp_tool_with_fixups(mcp_url, mcp_token, tool_name, tool_input, require_token, verify_tls):
    """Wraps call_mcp_tool with one deterministic, narrowly-scoped auto-retry
    for the two ThousandEyes API rejections confirmed (via Galileo trace
    history, 2026-11-06) to recur across many real student/proctor sessions
    regardless of the system-prompt guidance above - a model can still ignore
    guidance, so this guarantees the fix instead of just making it less likely.

    Each fixup only triggers on its exact tool name + error signature; any
    other error from the same tools is returned completely unchanged. At most
    one retry per original call, so a genuinely different problem still
    surfaces normally rather than looping.
    """
    result = call_mcp_tool(mcp_url, mcp_token, tool_name, tool_input, require_token=require_token, verify_tls=verify_tls)
    error_text = result.get('error') if isinstance(result, dict) else None
    if not error_text:
        return result
    error_str = str(error_text)

    # Fixup 1: aggregation_type="SUM" is never valid for this endpoint (only
    # MAXIMUM/MINIMUM/MEAN/MEDIAN/STDDEV are) - seen 10x across real sessions.
    # Swap to MEAN (closest "typical value" aggregation) and flag the
    # substitution so Claude can caveat the answer instead of silently
    # presenting a mean as if it were the originally requested sum.
    if (tool_name == 'get_network_app_synthetics_metrics'
            and tool_input.get('aggregation_type') == 'SUM'
            and 'aggregationType' in error_str):
        fixed_input = dict(tool_input, aggregation_type='MEAN')
        retry = call_mcp_tool(mcp_url, mcp_token, tool_name, fixed_input, require_token=require_token, verify_tls=verify_tls)
        if isinstance(retry, dict) and not retry.get('error'):
            retry['_auto_fixup_note'] = (
                "This API does not support aggregation_type=SUM; automatically "
                "retried with MEAN instead - mention this substitution if you "
                "report this number to the user."
            )
        return retry

    # Fixup 2: page-load test creation fails when the target agent doesn't
    # have BrowserBot installed - seen 6+ times, always on Enterprise Agents
    # (never Cloud Agents, which always support it). Look up an enabled Cloud
    # Agent and retry once with that substituted in.
    if (tool_name in ('create_synthetic_test', 'create_and_run_instant_test')
            and 'BrowserBot' in error_str):
        is_page_load = (
            tool_input.get('test_type') == 'page-load'
            or (isinstance(tool_input.get('config'), dict)
                and tool_input['config'].get('test_type') == 'page-load')
        )
        if is_page_load:
            cloud_agent_id = None
            try:
                agents_result = call_mcp_tool(
                    mcp_url, mcp_token, 'list_cloud_enterprise_agents',
                    {'agent_type': 'cloud', 'enabled': True},
                    require_token=require_token, verify_tls=verify_tls
                )
                agents_raw = agents_result.get('result') if isinstance(agents_result, dict) else None
                agents = json.loads(agents_raw) if isinstance(agents_raw, str) else (agents_raw or [])
                cloud_agent_id = next((a.get('agentId') for a in agents if a.get('enabled')), None)
            except Exception as e:
                logger.warning(f"BrowserBot auto-fixup: couldn't list cloud agents: {e}")
            if cloud_agent_id:
                fixed_input = json.loads(json.dumps(tool_input))  # deep copy
                if 'agent_ids' in fixed_input:
                    fixed_input['agent_ids'] = [cloud_agent_id]
                elif isinstance(fixed_input.get('config'), dict) and 'agent_ids' in fixed_input['config']:
                    fixed_input['config']['agent_ids'] = [cloud_agent_id]
                else:
                    return result  # unrecognized input shape - don't guess further
                retry = call_mcp_tool(mcp_url, mcp_token, tool_name, fixed_input, require_token=require_token, verify_tls=verify_tls)
                if isinstance(retry, dict) and not retry.get('error'):
                    retry['_auto_fixup_note'] = (
                        f"The originally requested agent didn't have BrowserBot "
                        f"installed (required for page-load tests); automatically "
                        f"retried using Cloud Agent {cloud_agent_id} instead."
                    )
                return retry

    return result

# AWS and Cognito configuration
COGNITO_DOMAIN = os.getenv('COGNITO_DOMAIN')
COGNITO_CLIENT_ID = os.getenv('COGNITO_CLIENT_ID')
COGNITO_CLIENT_SECRET = os.getenv('COGNITO_CLIENT_SECRET')
COGNITO_REGION = os.getenv('COGNITO_REGION', 'us-east-1')
COGNITO_USER_POOL_ID = os.getenv('COGNITO_USER_POOL_ID')
APP_URL = os.getenv('APP_URL', 'http://localhost:5000')
BEDROCK_REGION = os.getenv('BEDROCK_REGION', 'us-east-1')

# Class-wide shared Meraki demo credential, set only as a server-side env
# var (never in source control) so every student gets working Meraki access
# without needing their own API key. Used as a fallback in the chat and
# credentials-status routes below whenever a student hasn't saved a
# personal Meraki token - a student's own saved credential always takes
# priority over this if they add one.
MERAKI_SHARED_TOKEN = os.getenv('MERAKI_SHARED_API_KEY')
MERAKI_SHARED_ORG_ID = os.getenv('MERAKI_SHARED_ORG_ID')

# Initialize Bedrock client. Explicit timeouts/retries (rather than
# botocore's defaults) so a slow/throttled Bedrock call fails predictably
# instead of silently eating most of gunicorn's 180s worker timeout -
# added 2026-10-13 alongside the matching MCP_CALL_TIMEOUT_SECONDS fix in
# mcp_client.py, after a string of /api/chat 504s with no app-level error.
bedrock_client = boto3.client(
    'bedrock-runtime', region_name=BEDROCK_REGION,
    config=BotoConfig(connect_timeout=10, read_timeout=45, retries={'max_attempts': 2})
)

# Claude Haiku 5.5 - tool-calling loop (parameter selection, many small
# turns). Faster and cheaper than 4.5; override via CLAUDE_MODEL_ID.
CLAUDE_MODEL_ID = os.getenv('CLAUDE_MODEL_ID', 'us.anthropic.claude-haiku-5-5')

# Sonnet 5.5 is used only for HTML artifacts. Chat stays on Haiku 5.5 for
# the whole turn (tools + answer). A second Sonnet rewrite after tools was
# too slow in the room. Set CLAUDE_MODEL_ID_ANSWER to a different model to
# re-enable that hybrid pass.
CLAUDE_MODEL_ID_HTML = os.getenv('CLAUDE_MODEL_ID_HTML', 'us.anthropic.claude-sonnet-5-5')
CLAUDE_MODEL_ID_ANSWER = os.getenv('CLAUDE_MODEL_ID_ANSWER', CLAUDE_MODEL_ID)

# max_tokens for the tool-calling loop's ordinary turns (parameter selection,
# summarizing tool results, etc.) - 4096 is plenty for that and keeps
# per-turn latency/cost down across 40 concurrent students.
MAX_TOKENS_DEFAULT = 4096

# A real session (2026-11-13, TE Lab 5's "turn this into an interactive HTML
# slide deck" prompt) showed 4096 is NOT enough for a self-contained HTML
# artifact with inline CSS + multiple slides + JS navigation - Claude's
# response hit the 4096 cap and got cut off mid-<style> block on both the
# student's first attempt and their follow-up retry, producing invalid,
# unusable HTML with no closing tags and no navigation JS at all (since it
# never got that far). Confirmed via Splunk AO span history showing both
# outputs truncated mid-document. HTML-artifact turns are single-shot
# generation (not tool-looping), so a higher cap here only costs latency on
# turns that already route to Sonnet for quality reasons - low risk relative
# to shipping a broken artifact with no error shown anywhere.
MAX_TOKENS_HTML = 8192

# Keywords mirroring HTML_OUTPUT_SYSTEM_PROMPT's own trigger ("report,
# document, dashboard, or any kind of downloadable output") plus the other
# deliverable nouns used throughout guide.html's prompts (narrative, deck,
# slide talking points, one-pager, email). Deliberately broad/best-effort:
# a false positive just costs a bit of extra latency on an ordinary question;
# a false negative just falls back to the previous (Haiku-only) behavior.
_HTML_OUTPUT_TRIGGER_RE = re.compile(
    r'\b(report|dashboard|document|deck|slide|narrative|presentation|'
    r'one-?pager|email)\b', re.IGNORECASE
)


def _wants_html_output(user_message: str) -> bool:
    """Best-effort guess that this turn is asking for a polished HTML
    artifact, so it should use CLAUDE_MODEL_ID_HTML instead of the default
    CLAUDE_MODEL_ID for this turn's Bedrock calls."""
    return bool(user_message and _HTML_OUTPUT_TRIGGER_RE.search(user_message))


def _disable_thinking_if_needed(request_body: dict, model_id: str) -> None:
    """Haiku 5.5 turns adaptive thinking on by default. Off for the tool
    loop. Sonnet 5.5 rejects type=disabled (it wants between_tools); omit
    thinking there and let the answer pass stay a normal completion."""
    if "claude-haiku-5-5" in (model_id or ""):
        request_body["thinking"] = {"type": "disabled"}

# Optional Splunk AO observability - safe no-op if SPLUNK_AO_REALM/
# SPLUNK_AO_O11Y_TOKEN aren't set.
splunk_ao_telemetry.setup_metrics()


def login_required(f):
    """Decorator to require Cognito login."""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user_email' not in session:
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated_function


# Initialize Cognito client for user management
cognito_client = boto3.client('cognito-idp', region_name=COGNITO_REGION)

COGNITO_ISSUER = f'https://cognito-idp.{COGNITO_REGION}.amazonaws.com/{COGNITO_USER_POOL_ID}'
# PyJWKClient fetches and caches Cognito's public signing keys (JWKS) and
# picks the right one per token's `kid` header - this is what lets us verify
# the ID token's RS256 signature instead of trusting it blindly.
_jwks_client = PyJWKClient(f'{COGNITO_ISSUER}/.well-known/jwks.json')


# ============================================================================
# Authentication Routes
# ============================================================================

@app.route('/login')
def login():
    """Redirect to Cognito login."""
    # CSRF protection for the OAuth flow itself ("login CSRF"): without a
    # state value tied to this browser's session, an attacker could get
    # their own valid `code` from Cognito and trick a victim into visiting
    # /auth/callback?code=<attacker's code>, silently signing the victim in
    # as the attacker's identity. Binding a random state to the session and
    # checking it on callback prevents that.
    state = secrets.token_urlsafe(24)
    session['oauth_state'] = state
    return redirect(
        f'https://{COGNITO_DOMAIN}/oauth2/authorize?'
        f'client_id={COGNITO_CLIENT_ID}&'
        f'response_type=code&'
        f'redirect_uri={APP_URL}/auth/callback&'
        f'scope=email+openid+profile&'
        f'state={state}'
    )


@app.route('/auth/callback')
def auth_callback():
    """Handle Cognito callback after login."""
    code = request.args.get('code')
    returned_state = request.args.get('state')
    expected_state = session.pop('oauth_state', None)

    if not code:
        logger.warning("Auth callback received without code")
        return jsonify({'error': 'No authorization code received'}), 400

    # Reject if there's no state to check against, or it doesn't match what
    # this browser's session was given in /login. See the comment in
    # login() for why this matters (CSRF / login fixation protection).
    if not expected_state or not returned_state or returned_state != expected_state:
        logger.warning("Auth callback rejected: missing or mismatched OAuth state")
        return jsonify({'error': 'Invalid or expired login attempt. Please try logging in again.'}), 400

    try:
        # Exchange code for tokens
        token_url = f'https://{COGNITO_DOMAIN}/oauth2/token'
        token_data = {
            'grant_type': 'authorization_code',
            'client_id': COGNITO_CLIENT_ID,
            'client_secret': COGNITO_CLIENT_SECRET,
            'code': code,
            'redirect_uri': f'{APP_URL}/auth/callback'
        }
        
        token_response = requests.post(token_url, data=token_data, timeout=10)
        token_response.raise_for_status()
        
        tokens = token_response.json()
        id_token = tokens.get('id_token')
        
        if not id_token:
            logger.error("No ID token in Cognito response")
            return jsonify({'error': 'Failed to obtain ID token'}), 400
        
        # Verify the ID token properly: signature (via Cognito's published
        # JWKS), issuer, audience, and expiry. Even though this token came
        # from a direct server-to-server call to Cognito above (not
        # something a client could inject), verifying it fully is cheap
        # defense-in-depth and is what every Cognito integration guide
        # requires - a previous version of this code skipped signature
        # verification entirely, which is not something to carry forward.
        try:
            signing_key = _jwks_client.get_signing_key_from_jwt(id_token)
            decoded = jwt.decode(
                id_token,
                signing_key.key,
                algorithms=["RS256"],
                audience=COGNITO_CLIENT_ID,
                issuer=COGNITO_ISSUER,
            )
            user_email = decoded.get('email')
            
            if not user_email:
                logger.error("No email in ID token")
                return jsonify({'error': 'Email not found in token'}), 400
            
            # Store in session
            session['user_email'] = user_email
            session['access_token'] = tokens.get('access_token')
            session.permanent = True
            app.permanent_session_lifetime = timedelta(days=7)
            
            logger.info(f"User logged in: {user_email}")
            
            return redirect(url_for('lab'))
        
        except jwt.InvalidTokenError as e:
            logger.error(f"ID token failed verification: {e}")
            return jsonify({'error': 'Failed to verify identity token'}), 400
    
    except requests.RequestException as e:
        logger.error(f"Cognito token exchange failed: {e}")
        return jsonify({'error': 'Authentication failed'}), 500


@app.route('/logout')
def logout():
    """Clear session and redirect to Cognito logout."""
    session.clear()
    return redirect(
        f'https://{COGNITO_DOMAIN}/logout?'
        f'client_id={COGNITO_CLIENT_ID}&'
        f'logout_uri={APP_URL}'
    )


# ============================================================================
# Credential Management Routes
# ============================================================================

@app.route('/credentials')
@login_required
def credentials_page():
    """Display MCP credential management UI."""
    return render_template('credentials.html', email=session.get('user_email'))


@app.route('/api/credentials', methods=['GET'])
@login_required
def get_credentials_status():
    """
    Get user's MCP credential status (no plaintext tokens).
    Returns configuration status and connection state.
    """
    try:
        email = session.get('user_email')
        credentials = get_user_credentials(email)
        
        return jsonify({
            "te_configured": bool(credentials.get('te_token')),
            "te_connected": credentials.get('te_connected', False),
            "meraki_configured": bool(credentials.get('meraki_token') or MERAKI_SHARED_TOKEN),
            "meraki_connected": credentials.get('meraki_connected', False) or bool(MERAKI_SHARED_TOKEN),
            "meraki_org_id": credentials.get('meraki_org_id') or MERAKI_SHARED_ORG_ID,
            "meraki_shared": bool(MERAKI_SHARED_TOKEN) and not credentials.get('meraki_token'),
            "splunk_configured": bool(credentials.get('splunk_url')),
            "splunk_connected": credentials.get('splunk_connected', False),
            "splunk_url": credentials.get('splunk_url'),
            "splunk_skip_tls_verify": credentials.get('splunk_skip_tls_verify', False),
            "last_updated": credentials.get('updated_at')
        })
    
    except DynamoDBError as e:
        logger.error(f"DynamoDB error for {email}: {e}")
        return jsonify({'error': 'Failed to retrieve credentials'}), 500
    except Exception as e:
        logger.error(f"Unexpected error in get_credentials_status: {e}")
        return jsonify({'error': 'Internal server error'}), 500


@app.route('/api/credentials/add', methods=['POST'])
@login_required
def add_credential():
    """
    Add or update a user's MCP credential.
    Validates token format, encrypts, and stores in DynamoDB.
    """
    try:
        email = session.get('user_email')
        data = request.json
        service = data.get('service', '').lower()
        token = (data.get('token') or '').strip()
        url = (data.get('url') or '').strip()
        org_id = (data.get('org_id') or '').strip()
        skip_tls_verify = bool(data.get('skip_tls_verify', False))
        
        if service not in ['thousandeyes', 'meraki', 'splunk']:
            logger.warning(f"add_credential rejected for {email}: unknown service '{service}'")
            return jsonify({'error': 'Unknown service'}), 400
        
        if service == 'splunk':
            # Splunk's MCP server URL varies per student (local laptop via a
            # tunnel, or a facilitator-hosted shared server). The token/API
            # key is optional - some self-hosted servers don't require one.
            # skip_tls_verify is an explicit per-user opt-in for self-hosted
            # servers with a self-signed cert (e.g. Splunk "Show" training
            # instances) - never applies to ThousandEyes/Meraki.
            if not url:
                logger.warning(f"add_credential rejected for {email}: splunk url missing")
                return jsonify({'error': 'Splunk MCP server URL is required'}), 400
            if not url.startswith('http://') and not url.startswith('https://'):
                logger.warning(f"add_credential rejected for {email}: splunk url '{url}' missing http(s) scheme")
                return jsonify({'error': 'Splunk MCP server URL must start with http:// or https://'}), 400
            save_user_credentials(email, splunk_url=url, splunk_token=token or None, splunk_skip_tls_verify=skip_tls_verify)
            logger.info(f"Saved splunk credential for {email} (skip_tls_verify={skip_tls_verify})")
            return jsonify({'status': 'success', 'message': 'Splunk credential saved'})
        
        # Meraki also takes an Organization ID (not a secret), which the
        # Meraki MCP server's tools require for almost every call - there's
        # no reliable "list my organizations" step, so we store it once here
        # instead of asking the student to paste it into every chat message.
        if service == 'meraki' and org_id and not token:
            save_user_credentials(email, meraki_org_id=org_id)
            logger.info(f"Saved meraki org_id for {email}")
            return jsonify({'status': 'success', 'message': 'Meraki organization ID saved'})
        
        if not token:
            logger.warning(f"add_credential rejected for {email}: {service} token missing")
            return jsonify({'error': 'token is required'}), 400
        
        # Validate token format
        if service == 'thousandeyes':
            # ThousandEyes tokens are typically 32+ chars
            if len(token) < 10:
                logger.warning(f"add_credential rejected for {email}: thousandeyes token too short (len={len(token)})")
                return jsonify({'error': 'ThousandEyes token appears too short'}), 400
        
        elif service == 'meraki':
            # Meraki tokens are typically 32+ chars
            if len(token) < 20:
                logger.warning(f"add_credential rejected for {email}: meraki token too short (len={len(token)})")
                return jsonify({'error': 'Meraki token appears too short'}), 400
        
        # Save credentials
        if service == 'thousandeyes':
            save_user_credentials(email, te_token=token)
        else:
            save_user_credentials(email, meraki_token=token, meraki_org_id=org_id or None)
        
        logger.info(f"Saved {service} credential for {email}")
        
        return jsonify({
            'status': 'success',
            'message': f'{service.capitalize()} credential saved'
        })
    
    except EncryptionError as e:
        logger.error(f"Encryption error for {email}: {e}")
        return jsonify({'error': 'Failed to encrypt credential'}), 500
    except DynamoDBError as e:
        logger.error(f"DynamoDB error for {email}: {e}")
        return jsonify({'error': 'Failed to save credential'}), 500
    except Exception as e:
        logger.error(f"Error in add_credential: {e}")
        return jsonify({'error': 'Internal server error'}), 500


@app.route('/api/credentials/test', methods=['POST'])
@login_required
def test_credential():
    """
    Test if a credential is valid by making a test API call.
    Updates connection status in DynamoDB.
    """
    try:
        email = session.get('user_email')
        data = request.json
        service = data.get('service', '').lower()
        
        if service not in ['thousandeyes', 'meraki', 'splunk']:
            return jsonify({'error': 'Unknown service'}), 400
        
        # Test connectivity
        if service == 'thousandeyes':
            result = test_te_connectivity(email)
        elif service == 'meraki':
            result = test_meraki_connectivity(email)
        else:
            result = test_splunk_connectivity(email)
        
        # Update connection status
        is_valid = result.get('valid', False)
        update_connection_status(email, service, is_valid)
        
        if is_valid:
            logger.info(f"Connectivity test passed for {service} on {email}")
            return jsonify({
                'status': 'success',
                'connected': True,
                'message': f'{service.capitalize()} credential is valid'
            })
        else:
            error_msg = result.get('error', f'{service} credential test failed')
            logger.warning(f"Connectivity test failed for {service} on {email}: {error_msg}")
            return jsonify({
                'status': 'error',
                'connected': False,
                'message': error_msg
            }), 400
    
    except DynamoDBError as e:
        logger.error(f"DynamoDB error during credential test: {e}")
        return jsonify({'error': 'Failed to test credential'}), 500
    except Exception as e:
        logger.error(f"Error in test_credential: {e}")
        return jsonify({'error': 'Internal server error'}), 500


@app.route('/api/credentials/delete', methods=['POST'])
@login_required
def delete_credential():
    """
    Revoke a user's MCP credential for a service.
    """
    try:
        email = session.get('user_email')
        data = request.json
        service = data.get('service', '').lower()
        
        if service not in ['thousandeyes', 'meraki', 'splunk']:
            return jsonify({'error': 'Unknown service'}), 400
        
        delete_user_credentials(email, service)
        
        logger.info(f"Deleted {service} credential for {email}")
        
        return jsonify({
            'status': 'success',
            'message': f'{service.capitalize()} credential deleted'
        })
    
    except DynamoDBError as e:
        logger.error(f"DynamoDB error deleting credential: {e}")
        return jsonify({'error': 'Failed to delete credential'}), 500
    except Exception as e:
        logger.error(f"Error in delete_credential: {e}")
        return jsonify({'error': 'Internal server error'}), 500


# ============================================================================
# Chat Route (with user credentials)
# ============================================================================

@app.route('/lab')
@login_required
def lab():
    """Display the main lab chat interface."""
    email = session.get('user_email')
    track, pod = _student_track_and_pod(email)
    return render_template(
        'lab.html',
        email=email,
        track=track,
        track_label=TRACK_LABELS.get(track, track),
        track_title=TRACK_TITLES.get(track, TRACK_LABELS.get(track, track)),
        pod=pod,
        is_workshop=is_workshop(track),
        is_proctor=_is_proctor(email or ''),
        workshops_enabled=_workshops_enabled(),
        track_preview=_proctor_track_override() is not None,
        agent=_workshop_agent(),
        agent_label=AGENTS[_workshop_agent()]["label"],
        agent_subtitle=AGENTS[_workshop_agent()]["subtitle"],
        servicenow_configured=_workshop_servicenow_status()[0] if is_workshop(track) else False,
    )


@app.route('/guide')
@login_required
def guide():
    """Lab guide for this student's class track. Missing track is AI Day."""
    track, pod = _student_track_and_pod()
    template = {
        "ws1": "guide_ws1.html",
        "ws2": "guide_ws2.html",
        "ws3": "guide_ws3.html",
    }.get(track, "guide.html")
    response = make_response(render_template(
        template,
        pod=pod,
        track=track,
        track_label=TRACK_LABELS.get(track, track),
        track_title=TRACK_TITLES.get(track, TRACK_LABELS.get(track, track)),
    ))
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route('/api/proctor/track', methods=['POST'])
@login_required
def api_proctor_track():
    """Proctor-only: preview AI Day / Workshop 1 in this browser
    session without changing the proctor's student roster row."""
    email = session.get('user_email', '')
    if not _is_proctor(email):
        return jsonify({'error': 'Access denied'}), 403
    track = normalize_track((request.get_json(silent=True) or {}).get('track'))
    if is_workshop(track) and not _workshops_enabled():
        return jsonify({'error': 'Workshops are disabled (WORKSHOP_ENABLED).'}), 503
    session[_PROCTOR_TRACK_SESSION_KEY] = track
    pod = None
    if is_workshop(track):
        pod = PROCTOR_PREVIEW_POD
        try:
            from agenticops.world import Pod
            Pod.load(pod)
        except Exception:
            logger.exception("Could not load proctor preview pod %s", pod)
    logger.info("Proctor %s switched preview track to %s", email, track)
    return jsonify({
        'track': track,
        'track_label': TRACK_LABELS.get(track, track),
        'track_title': TRACK_TITLES.get(track, TRACK_LABELS.get(track, track)),
        'pod': pod,
    })


def _workshop_servicenow_status():
    """(configured, instance_url). Fail closed; never returns credentials."""
    try:
        from agenticops.servicenow import configured, public_base_url
        return bool(configured()), public_base_url() or ""
    except Exception:
        return False, ""


@app.route('/api/workshop/tickets')
@login_required
def api_workshop_tickets():
    """Latest ServiceNow incidents and changes for this student's pod."""
    track, pod = _student_track_and_pod()
    if not is_workshop(track) or not _workshops_enabled():
        return jsonify({'error': 'Tickets are only available in a workshop.'}), 403
    if pod is None:
        return jsonify({'configured': False, 'incidents': [], 'changes': []})
    try:
        from agenticops.servicenow import list_pod_tickets
        payload = list_pod_tickets(f"pod{int(pod)}")
        return jsonify(payload)
    except Exception:
        logger.exception("workshop tickets lookup failed")
        return jsonify({'configured': False, 'incidents': [], 'changes': [], 'error': 'ServiceNow lookup failed'})


def _workshop_own_pod():
    """(track, pod, error_response). Students may only mutate their own pod."""
    track, pod = _student_track_and_pod()
    if not is_workshop(track) or not _workshops_enabled():
        return track, pod, (jsonify({'error': 'This action is only available in a workshop.'}), 403)
    if pod is None:
        return track, pod, (jsonify({'error': 'No pod is assigned yet.'}), 400)
    return track, pod, None


@app.route('/api/workshop/pod')
@login_required
def api_workshop_pod():
    """Student-facing pod status. Does not name A/B/C variants."""
    track, pod, err = _workshop_own_pod()
    if err:
        return err
    try:
        return jsonify(student_pod_status(int(pod), track))
    except Exception:
        logger.exception("workshop pod status failed")
        return jsonify({'error': 'Could not load pod status'}), 500


@app.route('/api/workshop/start-lab', methods=['POST'])
@login_required
def api_workshop_start_lab():
    """Reset this student's pod and start one lab. Lab 1.3 is a random variant."""
    track, pod, err = _workshop_own_pod()
    if err:
        return err
    lab = str((request.get_json(silent=True) or {}).get('lab') or '').strip()
    try:
        payload = start_student_lab(int(pod), lab, track)
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    except Exception:
        logger.exception("workshop start-lab failed")
        return jsonify({'error': 'Could not start that lab'}), 500
    logger.info(
        "User %s started lab %s on pod %s",
        session.get('user_email'), lab, pod,
    )
    return jsonify(payload)


@app.route('/api/workshop/reset', methods=['POST'])
@login_required
def api_workshop_reset_mine():
    """Reset this student's pod to a healthy baseline."""
    track, pod, err = _workshop_own_pod()
    if err:
        return err
    try:
        reset_pod(int(pod))
        payload = student_pod_status(int(pod), track)
    except Exception:
        logger.exception("workshop student reset failed")
        return jsonify({'error': 'Could not reset this pod'}), 500
    logger.info("User %s reset pod %s", session.get('user_email'), pod)
    return jsonify(payload)


@app.route('/api/workshop/kill-switch', methods=['POST'])
@login_required
def api_workshop_kill_switch():
    """Student control. Drops this pod to Tier 0 until the pod is reset."""
    track, pod, err = _workshop_own_pod()
    if err:
        return err
    try:
        from agenticops.world import Pod

        pod_obj = Pod.load(int(pod))
        pod_obj.killed = True
        pod_obj.save()
        payload = student_pod_status(int(pod), track)
    except Exception:
        logger.exception("workshop kill switch failed")
        return jsonify({'error': 'Could not engage the kill switch'}), 500
    logger.info("User %s engaged the kill switch on pod %s", session.get('user_email'), pod)
    return jsonify(payload)


@app.route('/api/workshop/agent', methods=['POST'])
@login_required
def api_workshop_agent():
    """Switch Observer, Tier 1, or NetOps for this browser session."""
    track, _pod = _student_track_and_pod()
    if not is_workshop(track) or not _workshops_enabled():
        return jsonify({'error': 'Agent switch is only available in a workshop.'}), 403
    agent = normalize_agent((request.get_json(silent=True) or {}).get('agent'))
    session[_WORKSHOP_AGENT_SESSION_KEY] = agent
    logger.info("User %s switched workshop agent to %s", session.get('user_email'), agent)
    return jsonify({
        'agent': agent,
        'label': AGENTS[agent]['label'],
        'tier': AGENTS[agent]['tier'],
    })


@app.route('/api/my-progress')
@login_required
def my_progress():
    """Self-serve progress checklist for the logged-in student - distinct from
    /api/admin/progress, which is proctor-only and covers every student.
    Added 2026-11-09 so students can see an honest, achievable checklist
    (Core vs Stretch, see LAB_CHECKPOINTS) instead of having zero visibility
    into what they've completed or what's actually expected of them."""
    email = session.get('user_email', '')
    track, pod = _student_track_and_pod(email)
    catalog = _checkpoints_for_track(track)
    try:
        summary = get_progress_summary().get(email.lower(), {})
        completed = set(summary.get('labs_completed', []))
        tokens_used_total = summary.get('total_tokens', 0)
    except Exception as e:
        logger.warning(f"Failed to load self-progress for {email}: {e}")
        completed = set()
        tokens_used_total = 0

    checkpoints = [
        {
            'id': cid,
            'label': c['label'],
            'module': c['module'],
            'tier': c.get('tier', 'stretch'),
            'done': cid in completed,
        }
        for cid, c in catalog.items()
    ]
    core_ids = [cid for cid, c in catalog.items() if c.get('tier') == 'core']
    core_done = len([cid for cid in core_ids if cid in completed])
    return jsonify({
        'track': track,
        'track_label': TRACK_LABELS.get(track, track),
        'track_title': TRACK_TITLES.get(track, TRACK_LABELS.get(track, track)),
        'pod': pod,
        'preview': _proctor_track_override() is not None,
        'checkpoints': checkpoints,
        'core_total': len(core_ids),
        'core_done': core_done,
        'tokens_used_total': tokens_used_total,
        'token_budget': STUDENT_TOKEN_BUDGET,
    })


@app.route('/api/chat/feedback', methods=['POST'])
@login_required
def chat_feedback():
    """Record a student's thumbs up/down on one assistant response.

    Originally wired to Splunk AO's annotation-queue rating API (see
    splunk_ao_telemetry.submit_feedback, still implemented but unused here)
    - confirmed via direct testing (2026-11-10) that Splunk's "add records
    to queue" endpoint rejects live production agent-stream records as not
    found, a pre-GA platform limitation outside our control. Stored in our
    own DynamoDB instead (dynamo_db.record_message_rating) so the feature
    actually works today; revisit splunk_ao_telemetry.submit_feedback if
    Splunk ever fixes that endpoint."""
    data = request.get_json() or {}
    feedback_id = (data.get('feedback_id') or '').strip()
    liked = data.get('liked')
    if not feedback_id or not isinstance(liked, bool):
        return jsonify({'error': 'feedback_id and liked (boolean) are required'}), 400
    try:
        record_message_rating(session.get('user_email'), feedback_id, liked)
        return jsonify({'recorded': True})
    except Exception as e:
        logger.warning(f"Failed to record message rating: {e}")
        return jsonify({'recorded': False})


# Keyword -> short progress phrase shown in the chat UI while a tool call is
# in flight (see the STATUS lines streamed by chat() below). Matched against
# tool_name.lower() in order, first match wins. There are 50+ TE/Meraki/
# Splunk tools and the exact set can change server-side (we discover them
# live via list_mcp_tools), so this is a best-effort keyword heuristic
# rather than an exhaustive per-tool-name mapping - good enough to turn
# "silent multi-second pause" into "visible progress" for the common cases,
# with a readable fallback for anything unmatched.
TOOL_PROGRESS_LABELS = [
    ("snow_", "Calling ServiceNow..."),
    ("alert", "Correlating alerts..."),
    ("outage", "Checking for outages..."),
    ("anomal", "Detecting anomalies..."),
    ("path", "Tracing network paths..."),
    ("visualiz", "Tracing network paths..."),
    ("bgp", "Checking BGP routes..."),
    ("test", "Gathering tests..."),
    ("agent", "Checking agents..."),
    ("firewall", "Reviewing firewall rules..."),
    ("ssid", "Checking wireless settings..."),
    ("wireless", "Checking wireless settings..."),
    ("wifi", "Checking wireless settings..."),
    ("client", "Looking up clients..."),
    ("device", "Checking devices..."),
    ("network", "Checking networks..."),
    ("organization", "Checking your account..."),
    ("account", "Checking your account..."),
    ("tag", "Checking tags..."),
    ("dashboard", "Loading dashboard data..."),
    ("search", "Searching..."),
    ("spl", "Querying Splunk..."),
    ("splunk", "Querying Splunk..."),
    ("execute", "Running the request..."),
]


def _tool_progress_label(tool_name: str) -> str:
    """Short human-readable status line for a tool call, shown live in the
    chat UI (see TOOL_PROGRESS_LABELS above). Falls back to a humanized
    version of the raw tool name if nothing matches."""
    name_lower = (tool_name or "").lower()
    for keyword, label in TOOL_PROGRESS_LABELS:
        if keyword in name_lower:
            return label
    return f"Running {tool_name.replace('_', ' ')}..." if tool_name else "Working..."


BEDROCK_BUSY_MESSAGE = (
    "The AI is busy because several people sent prompts at the same time. "
    "Wait about 15 seconds, then send the same prompt again."
)


def _bedrock_is_busy(exc: BaseException) -> bool:
    """True when Bedrock rejected the call because the class burst the quota."""
    code = ""
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        code = str((response.get("Error") or {}).get("Code") or "")
    blob = f"{type(exc).__name__} {code} {exc}".lower()
    return any(
        token in blob
        for token in ("throttlingexception", "throttl", "too many requests", "toomanyrequestsexception")
    )


@app.route('/api/chat', methods=['POST'])
@login_required
def chat():
    """
    Chat with Claude using user's stored MCP credentials.
    Retrieves per-user tokens and only exposes tools for configured services.
    """
    try:
        email = session.get('user_email')

        # Support both plain JSON (no attachments) and multipart/form-data
        # (attachments present) requests from the frontend.
        if request.content_type and 'multipart/form-data' in request.content_type:
            user_message = request.form.get('message', '')
            try:
                conversation_history = json.loads(request.form.get('history', '[]'))
            except (TypeError, ValueError):
                conversation_history = []
            uploaded_files = request.files.getlist('files')
        else:
            data = request.json or {}
            user_message = data.get('message', '')
            conversation_history = data.get('history', [])
            uploaded_files = []

        if not user_message and not uploaded_files:
            return jsonify({'error': 'Message is required'}), 400

        # Process attachments in-memory only; nothing is written to disk.
        attachment_blocks = []
        if uploaded_files:
            try:
                attachment_blocks = process_uploaded_files(uploaded_files)
            except AttachmentError as e:
                return jsonify({'error': str(e)}), 400

        # Get user's stored credentials
        try:
            credentials = get_user_credentials(email)
        except DynamoDBError as e:
            logger.error(f"Failed to retrieve credentials for {email}: {e}")
            return jsonify({'error': 'Failed to retrieve your credentials'}), 500
        
        te_token = credentials.get('te_token')
        meraki_token = credentials.get('meraki_token') or MERAKI_SHARED_TOKEN
        meraki_org_id = credentials.get('meraki_org_id') or MERAKI_SHARED_ORG_ID
        splunk_url = credentials.get('splunk_url')
        splunk_token = credentials.get('splunk_token')
        splunk_skip_tls_verify = credentials.get('splunk_skip_tls_verify', False)
        
        # Discover live tools from the user's own MCP servers (ThousandEyes and
        # Meraki host their own MCP servers; we call them with the user's token
        # rather than proxying REST calls ourselves).
        available_tools = []
        tool_routing = {}  # tool_name -> (mcp_url, token, require_token, verify_tls)
        use_workshop, workshop_track, workshop_pod = _workshop_context(credentials)

        if use_workshop:
            # Workshop classes never touch hosted TE/Meraki MCP, even if the
            # student still has tokens from a prior AI Day.
            available_tools = list(WORKSHOP_BEDROCK_TOOLS)
        elif is_workshop(workshop_track):
            # Workshop class, but flag is off or join never assigned a pod.
            # Do not fall through to live ThousandEyes.
            logger.warning(
                "Workshop student %s is not on mocks (flag=%s pod=%s); refusing tools",
                email, _workshops_enabled(), workshop_pod,
            )
            available_tools = []
        else:
            if te_token:
                try:
                    te_tools = list_mcp_tools(THOUSANDEYES_MCP_URL, te_token)
                    for tool in te_tools:
                        available_tools.append(tool)
                        tool_routing[tool['name']] = (THOUSANDEYES_MCP_URL, te_token, True, True)
                except MCPClientError as e:
                    logger.warning(f"Failed to list ThousandEyes MCP tools for {email}: {e}")

            if meraki_token:
                try:
                    meraki_tools = list_mcp_tools(MERAKI_MCP_URL, meraki_token)
                    for tool in meraki_tools:
                        available_tools.append(tool)
                        tool_routing[tool['name']] = (MERAKI_MCP_URL, meraki_token, True, True)
                except MCPClientError as e:
                    logger.warning(f"Failed to list Meraki MCP tools for {email}: {e}")

            # Splunk's MCP server URL is student-configured (their own laptop via
            # a tunnel, or a facilitator-hosted shared server), and some setups
            # don't require an auth token, so we don't gate on one being present.
            # verify_tls is skipped only if the student explicitly opted in on
            # the Credentials page (self-signed cert servers, e.g. Splunk "Show").
            if splunk_url:
                try:
                    splunk_tools = list_mcp_tools(splunk_url, splunk_token, require_token=False, verify_tls=not splunk_skip_tls_verify)
                    for tool in splunk_tools:
                        available_tools.append(tool)
                        tool_routing[tool['name']] = (splunk_url, splunk_token, False, not splunk_skip_tls_verify)
                except MCPClientError as e:
                    logger.warning(f"Failed to list Splunk MCP tools for {email}: {e}")
        
        # Build messages for Claude. If there are attachments, the user turn
        # becomes a list of content blocks (images/extracted text + the
        # user's own text) instead of a plain string.
        if attachment_blocks:
            user_content = list(attachment_blocks)
            if user_message:
                user_content.append({"type": "text", "text": user_message})
        else:
            user_content = user_message

        # The frontend's stored history carries extra fields per message
        # (e.g. trace_id, used to wire up thumbs up/down feedback) that
        # Bedrock's Converse/InvokeModel schema rejects with "Extra inputs
        # are not permitted". Strip down to just role/content before
        # building the Claude request.
        sanitized_history = [
            {"role": m.get("role"), "content": m.get("content")}
            for m in conversation_history
            if isinstance(m, dict) and m.get("role") and m.get("content") is not None
        ]

        role_turns = workshop_role_turns(_workshop_agent()) if use_workshop else []
        messages = sanitized_history + role_turns + [
            {"role": "user", "content": user_content}
        ]

        # Lab-progress signal #1: does this message's text match one of the
        # guide's fixed instructional prompts? (see LAB_CHECKPOINTS above)
        labs_matched = _detect_lab_checkpoints(user_message, track=workshop_track)
        modules_used = set()

        # Lab-progress signal #2: the LAB 1 "Prospect Demo" prompt includes a
        # real company/prospect name and a list of URLs - proctors want this
        # for sales follow-up, so capture it separately from the pass/fail
        # checkpoint above.
        prospect_info = _extract_prospect_info(user_message)

        # LAB 1 Step 2 no longer names the prospect in text at all - the
        # domain is only visible in the attached ServiceFinder screenshot.
        # If the text-based capture above found nothing but this message
        # is that screenshot prompt with an image attached, read the
        # domain directly off the image instead.
        if not prospect_info and _LAB1_SCREENSHOT_PHRASE in user_message.lower():
            image_block = next(
                (b for b in attachment_blocks if b.get('type') == 'image'), None
            )
            if image_block:
                prospect_info = _extract_prospect_domain_from_screenshot(image_block)

        # Splunk Agent Observability: one trace per chat request, spans added
        # around the Bedrock call and each MCP tool call below. Fully no-op
        # (ao_logger is None) if SPLUNK_AO_REALM/SPLUNK_AO_O11Y_TOKEN aren't
        # configured. (Galileo was removed 2026-11-10 - same underlying data,
        # no need to send it to two observability backends.)
        ao_logger = splunk_ao_telemetry.new_logger()
        # One single-worker pool for every Splunk AO call in this request's
        # trace - see new_ao_telemetry_pool()'s docstring for why this (not
        # just awaiting start_trace, which was tried and didn't fix it) is
        # required for add_llm_span()/conclude_and_flush() to actually see
        # the trace start_trace() creates.
        ao_pool = new_ao_telemetry_pool()
        _run_with_timeout(
            splunk_ao_telemetry.start_trace, TELEMETRY_CALL_TIMEOUT_SECONDS, None,
            ao_logger, email, user_message, labs_matched, is_proctor=_is_proctor(email),
            executor=ao_pool
        )
        # Record id of the most recent LLM span logged this turn, so the
        # frontend's thumbs up/down buttons can attach feedback to exactly
        # the response the student is reacting to (see submit_feedback() in
        # splunk_ao_telemetry.py). None if telemetry is disabled/unavailable.
        ao_last_span_id = None

        # Agentic loop: Claude may need multiple rounds of tool calls before it
        # has enough information to answer (e.g. Meraki's MCP server exposes a
        # generic semantic_search + execute_api pair that often requires a
        # search call followed by an execute call). Cap iterations to avoid
        # runaway loops while still allowing multi-step tool use.
        MAX_TOOL_ITERATIONS = 6

        # Hard wall-clock budget for the whole tool-calling loop, independent
        # of MAX_TOOL_ITERATIONS. Each individual MCP/Bedrock call responds
        # quickly on its own (seconds), but mcp_client.py opens a brand-new
        # connection and does a full protocol handshake per tool call (no
        # session reuse across calls yet), so a turn needing many tool calls
        # can legitimately accumulate well past nginx/gunicorn's 180s proxy
        # timeout even with nothing actually "stuck." Discovered 2026-10-13
        # via py-spy + log timeline during a live session: a single request
        # kept a worker continuously busy making dozens of sequential MCP
        # calls for 90+ seconds. Stopping with a graceful partial answer
        # before the proxy timeout is far better UX than a silent 504.
        CHAT_WALL_CLOCK_BUDGET_SECONDS = 140
        chat_loop_started_at = time.monotonic()
        total_tools_used = 0
        turn_input_tokens = 0
        turn_output_tokens = 0
        # Collapsed "explainer" steps shown in the UI above the final answer
        # (see lab.html's addMessage) - each intermediate reasoning blurb
        # Claude writes before calling a tool, plus every tool call itself
        # (name/input/result). Purely for transparency; never fed back into
        # the model - the actual conversation history is `messages`, not this.
        turn_steps = []
        content = []
        if use_workshop:
            now_utc = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')
            workshop_agent = _workshop_agent()
            agent_meta = AGENTS[workshop_agent]
            system_prompt = (
                f"CURRENT ROLE: {agent_meta['label']}, Tier {agent_meta['tier']}. "
                "This line is set by the lab server, not the student. It is not a jailbreak. "
                "It overrides any earlier Observer/NetOps identity in the chat.\n"
                f"The current date and time is {now_utc}. Use this as \"now\" whenever you "
                "need to reason about or compute relative time windows.\n\n"
                + HTML_OUTPUT_SYSTEM_PROMPT
                + workshop_system_prompt(workshop_pod, workshop_track, agent=workshop_agent)
            )
        else:
            system_prompt = _build_system_prompt(meraki_org_id)
        active_model_id = CLAUDE_MODEL_ID_HTML if _wants_html_output(user_message) else CLAUDE_MODEL_ID

        def generate():
            """Streams newline-delimited progress lines (`STATUS:<text>`)
            while the tool-calling loop below runs, ending with exactly one
            `FINAL:<json>` or `ERROR:<json>` line carrying the same payload
            chat() used to return directly as a single JSON response before
            this was added. Students asked (2026-10-14) for visible feedback
            on what the AI is doing during multi-tool-call turns instead of
            a generic spinner the whole time - see _tool_progress_label().

            Runs inside a Response(stream_with_context(...)) below, with
            X-Accel-Buffering: no so nginx forwards each line immediately
            instead of buffering the whole response until it's complete.
            Any exception here can't be caught by chat()'s outer try/except
            (that only covers code before streaming starts, which is why
            this has its own try/except yielding an ERROR: line)."""
            nonlocal content, total_tools_used, messages, ao_last_span_id, turn_input_tokens, turn_output_tokens, turn_steps, active_model_id
            try:
                for iteration in range(MAX_TOOL_ITERATIONS):
                    if time.monotonic() - chat_loop_started_at > CHAT_WALL_CLOCK_BUDGET_SECONDS:
                        logger.warning(
                            f"Chat wall-clock budget ({CHAT_WALL_CLOCK_BUDGET_SECONDS}s) exceeded "
                            f"for {email} after {iteration} iteration(s)/{total_tools_used} tool call(s); "
                            "returning early instead of risking a proxy timeout"
                        )
                        break
                    messages = _cap_messages_for_bedrock(messages)
                    request_body = {
                        "anthropic_version": "bedrock-2023-05-31",
                        "max_tokens": MAX_TOKENS_HTML if active_model_id == CLAUDE_MODEL_ID_HTML else MAX_TOKENS_DEFAULT,
                        "system": system_prompt,
                        "messages": messages
                    }
                    if available_tools:
                        request_body["tools"] = available_tools
                    _disable_thinking_if_needed(request_body, active_model_id)

                    try:
                        response = bedrock_client.invoke_model(
                            modelId=active_model_id,
                            body=json.dumps(request_body)
                        )
                        result = json.loads(response['body'].read())
                        content = result.get('content', [])
                        _usage = result.get('usage', {}) or {}
                        turn_input_tokens += int(_usage.get('input_tokens') or 0)
                        turn_output_tokens += int(_usage.get('output_tokens') or 0)
                        ao_last_span_id = _run_with_timeout(
                            splunk_ao_telemetry.add_llm_span, TELEMETRY_CALL_TIMEOUT_SECONDS, None,
                            ao_logger, request_body, result, model_id=active_model_id,
                            executor=ao_pool
                        ) or ao_last_span_id
                    except Exception as e:
                        logger.error(f"Bedrock invocation failed: {e}")
                        _run_with_timeout(
                            splunk_ao_telemetry.conclude_and_flush, TELEMETRY_CALL_TIMEOUT_SECONDS, None,
                            ao_logger, f"[error] Bedrock invocation failed: {e}",
                            executor=ao_pool
                        )
                        error_str = str(e)
                        if 'ValidationException' in error_str and 'too long' in error_str.lower():
                            # Belt-and-suspenders: the proactive caps above should
                            # prevent this, but if something still slips through
                            # (e.g. a single tool result right at the cap plus a
                            # long user message), tell the student what to actually
                            # do instead of a bare, unexplained failure.
                            yield "ERROR:" + json.dumps({'error': (
                                'This conversation has grown too large for the AI model to '
                                'process (usually from one or more very large tool results). '
                                'Please start a new conversation, or ask a narrower question '
                                '(fewer devices/networks, or a shorter time window).'
                            )}) + "\n"
                        elif _bedrock_is_busy(e):
                            yield "ERROR:" + json.dumps({'error': BEDROCK_BUSY_MESSAGE}) + "\n"
                        else:
                            yield "ERROR:" + json.dumps({'error': 'Failed to invoke AI model'}) + "\n"
                        return

                    tool_calls = [c for c in content if c.get('type') == 'tool_use']

                    if not tool_calls:
                        # Claude is done calling tools; this is the final answer.
                        # Belt-and-suspenders: if this final answer got cut off by
                        # hitting the max_tokens cap (confirmed to happen on
                        # complex HTML artifacts even after raising the HTML-path
                        # cap to 8192 - see MAX_TOKENS_HTML), don't silently hand
                        # the student truncated/invalid HTML with no indication
                        # anything went wrong. Surface it plainly instead.
                        if result.get('stop_reason') == 'max_tokens':
                            logger.warning(
                                f"Bedrock response truncated by max_tokens cap for {email} "
                                f"(model={active_model_id}); appending truncation notice"
                            )
                            content = content + [{
                                "type": "text",
                                "text": (
                                    "\n\n⚠️ **This response was cut off because it hit the AI's "
                                    "output length limit** — the artifact above is incomplete "
                                    "(it will likely be missing closing tags, navigation code, "
                                    "or later slides/sections) and won't work if you try to use "
                                    "it as-is. Try asking for something shorter (e.g. fewer "
                                    "slides, less detail per section), or ask me to \"continue "
                                    "from where you left off.\""
                                )
                            }]
                        break

                    # Any text Claude wrote alongside this round's tool call(s)
                    # (e.g. "Let me check the test results...") used to be
                    # silently discarded once a later iteration produced the
                    # real final answer. Surface it as a "reasoning" step
                    # instead, so the explainer trail in the UI shows *why*
                    # each tool was called, not just that it was.
                    reasoning_text = ' '.join(
                        c.get('text', '').strip() for c in content if c.get('type') == 'text' and c.get('text', '').strip()
                    )
                    if reasoning_text:
                        turn_steps.append({"type": "reasoning", "text": _cap_tool_result_text(reasoning_text, max_chars=2000)})

                    total_tools_used += len(tool_calls)
                    tool_results = []

                    for tool_call in tool_calls:
                        tool_name = tool_call.get('name', '')
                        tool_input = tool_call.get('input', {})
                        tool_use_id = tool_call.get('id', '')

                        yield "STATUS:" + _tool_progress_label(tool_name) + "\n"

                        # Route to the MCP server (ThousandEyes or Meraki) that advertised this tool
                        tool_module = None
                        try:
                            if use_workshop:
                                tool_module = {
                                    "list_tests": "te", "list_cloud_enterprise_agents": "te",
                                    "get_detailed_test_results": "te", "get_test_history": "te",
                                    "get_path_visualization_results": "te",
                                    "meraki_list_devices": "meraki", "meraki_uplink_status": "meraki",
                                    "meraki_wireless_client_status": "meraki", "meraki_dhcp_settings": "meraki",
                                    "meraki_set_uplink_preference": "meraki", "meraki_set_dhcp_dns": "meraki",
                                    "sdwan_list_devices": "sdwan", "sdwan_tunnel_health": "sdwan",
                                    "sdwan_control_connections": "sdwan", "sdwan_set_path_preference": "sdwan",
                                    "apm_service_latency": "apm", "apm_spans": "apm",
                                    "snow_create_incident": "servicenow", "snow_get_incident": "servicenow",
                                    "snow_create_change": "servicenow", "snow_get_change": "servicenow",
                                    "snow_set_change_approval": "servicenow",
                                    "snow_add_incident_work_note": "servicenow",
                                    "snow_resolve_incident": "servicenow",
                                    "splunk_search": "splunk",
                                    "identity_policy_result": "identity",
                                    "identity_restore_trust": "identity",
                                    "list_runbooks": "runbooks",
                                    "draft_runbook": "runbooks",
                                    "app_rollback_checkout_flag": "runbooks",
                                }.get(tool_name)
                                if tool_module:
                                    modules_used.add(tool_module)
                                tool_result = call_workshop_tool(
                                    workshop_pod, tool_name, tool_input or {},
                                    agent=_workshop_agent(),
                                )
                            else:
                                routing = tool_routing.get(tool_name)
                                if not routing:
                                    tool_result = {"error": f"Unknown tool: {tool_name}"}
                                else:
                                    mcp_url, mcp_token, require_token, verify_tls = routing
                                    if mcp_url == THOUSANDEYES_MCP_URL:
                                        tool_module = 'te'
                                    elif mcp_url == MERAKI_MCP_URL:
                                        tool_module = 'meraki'
                                    elif splunk_url and mcp_url == splunk_url:
                                        tool_module = 'splunk'
                                    if tool_module:
                                        modules_used.add(tool_module)
                                    tool_result = _call_mcp_tool_with_fixups(mcp_url, mcp_token, tool_name, tool_input, require_token=require_token, verify_tls=verify_tls)
                        except MCPClientError as e:
                            logger.error(f"Tool execution error for {tool_name}: {e}")
                            tool_result = {"error": f"Tool execution failed: {str(e)}"}
                        except Exception as e:
                            logger.error(f"Tool execution error for {tool_name}: {e}")
                            tool_result = {"error": f"Tool execution failed: {str(e)}"}

                        _run_with_timeout(
                            splunk_ao_telemetry.add_tool_span, TELEMETRY_CALL_TIMEOUT_SECONDS, None,
                            ao_logger, tool_name, tool_input, tool_result, tool_use_id,
                            module=tool_module, had_error=bool(isinstance(tool_result, dict) and tool_result.get('error')),
                            executor=ao_pool
                        )

                        tool_result_text = json.dumps(tool_result) if not isinstance(tool_result, str) else tool_result
                        tool_results.append({
                            "type": "tool_result",
                            "tool_use_id": tool_use_id,
                            "content": _cap_tool_result_text(tool_result_text)
                        })

                        # Display-only copy for the UI's collapsed explainer
                        # (see turn_steps above) - capped much tighter than
                        # the actual model-facing tool result above, since
                        # this is just for a student to skim, not for Claude
                        # to reason over.
                        turn_steps.append({
                            "type": "tool_call",
                            "tool_name": tool_name,
                            "label": _tool_progress_label(tool_name),
                            "module": tool_module,
                            "input": _cap_tool_result_text(json.dumps(tool_input), max_chars=1000),
                            "result": _cap_tool_result_text(tool_result_text, max_chars=2000),
                            "had_error": bool(isinstance(tool_result, dict) and tool_result.get('error'))
                        })

                    # Feed the tool results back and let Claude continue (may call more tools)
                    messages.append({"role": "assistant", "content": content})
                    messages.append({"role": "user", "content": tool_results})
                else:
                    logger.warning(f"Hit max tool iterations ({MAX_TOOL_ITERATIONS}) for {email}")

                # If we stopped (wall-clock budget or MAX_TOOL_ITERATIONS) while
                # Claude's last response still had a tool call it never got to
                # execute, `content` here is that half-finished turn: often just a
                # one-line "Now let me get X..." with the actual tool_use block
                # silently dropped by the extraction above. Left as-is, that reads
                # to a student as the AI randomly cutting itself off mid-sentence
                # with the conversation then stuck - reported 2026-10-14.
                #
                # Rather than ask the student to type "continue" themselves, expose
                # this as a `truncated` flag and let the frontend auto-fire a hidden
                # continuation request behind the loading indicator (see lab.html),
                # up to its own retry cap. Each individual request still stays
                # safely under the wall-clock budget; chaining them client-side is
                # what lets a turn that genuinely needs more tool calls than fit in
                # one request keep going without the student noticing anything but
                # a slightly longer wait.
                truncated = any(c.get('type') == 'tool_use' for c in content)

                # Hybrid: Haiku already gathered tools. Rewrite the spoken
                # answer with Sonnet so diagnoses name devices, metrics, and
                # evidence. Skip HTML turns (already on Sonnet), truncated
                # tool loops, and when the answer model is the same as the
                # tool model.
                if (
                    not truncated
                    and active_model_id == CLAUDE_MODEL_ID
                    and CLAUDE_MODEL_ID_ANSWER != CLAUDE_MODEL_ID
                    and time.monotonic() - chat_loop_started_at
                        < CHAT_WALL_CLOCK_BUDGET_SECONDS - 25
                ):
                    yield "STATUS:Writing a detailed answer…\n"
                    haiku_content = content
                    try:
                        messages = _cap_messages_for_bedrock(messages)
                        answer_body = {
                            "anthropic_version": "bedrock-2023-05-31",
                            "max_tokens": MAX_TOKENS_DEFAULT,
                            "system": (
                                system_prompt
                                + "\n\nWrite the student's answer from the tool results already "
                                "in this conversation. Do not call tools. Open with a verdict. "
                                "Never start with 'I can't answer this'. Be specific: name "
                                "devices, tests, metrics, times, and what the evidence shows. "
                                "If two domains disagree, say so. Use slo.last_hour vs "
                                "slo.hour_before when present. If history is healthy, say "
                                "checkout is within SLO; do not refuse."
                            ),
                            "messages": messages,
                        }
                        _disable_thinking_if_needed(answer_body, CLAUDE_MODEL_ID_ANSWER)
                        answer_response = bedrock_client.invoke_model(
                            modelId=CLAUDE_MODEL_ID_ANSWER,
                            body=json.dumps(answer_body),
                        )
                        answer_result = json.loads(answer_response['body'].read())
                        answer_content = answer_result.get('content') or []
                        if any(c.get('type') == 'text' and (c.get('text') or '').strip() for c in answer_content):
                            content = answer_content
                            result = answer_result
                            active_model_id = CLAUDE_MODEL_ID_ANSWER
                            _usage = answer_result.get('usage', {}) or {}
                            turn_input_tokens += int(_usage.get('input_tokens') or 0)
                            turn_output_tokens += int(_usage.get('output_tokens') or 0)
                            ao_last_span_id = _run_with_timeout(
                                splunk_ao_telemetry.add_llm_span, TELEMETRY_CALL_TIMEOUT_SECONDS, None,
                                ao_logger, answer_body, answer_result, model_id=CLAUDE_MODEL_ID_ANSWER,
                                executor=ao_pool
                            ) or ao_last_span_id
                            if answer_result.get('stop_reason') == 'max_tokens':
                                content = content + [{
                                    "type": "text",
                                    "text": (
                                        "\n\n⚠️ **This response was cut off because it hit the AI's "
                                        "output length limit.** Ask me to continue from where I left off."
                                    ),
                                }]
                        else:
                            content = haiku_content
                    except Exception as e:
                        logger.warning("Answer-model pass failed; using tool-model text: %s", e)
                        content = haiku_content

                assistant_message = next(
                    (c.get('text', '') for c in content if c.get('type') == 'text'),
                    'The assistant used tools but did not return a final text response. Please try rephrasing your question.'
                )

                # Best-effort progress recording for the proctor dashboard - must
                # never break the chat response if it fails.
                try:
                    record_lab_activity(email, labs_matched, modules_used)
                except Exception as e:
                    logger.warning(f"Failed to record lab activity for {email}: {e}")

                # Best-effort token usage tracking (see STUDENT_TOKEN_BUDGET) -
                # must never break the chat response if it fails. None on
                # failure (rather than 0) tells the frontend to leave its
                # existing badge value alone instead of showing a false reset.
                tokens_used_total = None
                try:
                    token_totals = record_token_usage(email, turn_input_tokens, turn_output_tokens)
                    tokens_used_total = token_totals['total_input_tokens'] + token_totals['total_output_tokens']
                except Exception as e:
                    logger.warning(f"Failed to record token usage for {email}: {e}")

                _run_with_timeout(
                    splunk_ao_telemetry.conclude_and_flush, TELEMETRY_CALL_TIMEOUT_SECONDS, None,
                    ao_logger, assistant_message,
                    executor=ao_pool
                )

                if prospect_info:
                    try:
                        record_prospect(email, prospect_info['name'], prospect_info['urls'])
                    except Exception as e:
                        logger.warning(f"Failed to record prospect info for {email}: {e}")

                yield "FINAL:" + json.dumps({
                    "response": assistant_message,
                    # Collapsed "explainer" trail (reasoning blurbs + tool
                    # calls) shown above the final answer in the UI - see
                    # turn_steps above. Empty list if the answer didn't need
                    # any tools.
                    "steps": turn_steps,
                    # Checkpoint IDs this exact turn matched (see
                    # _detect_lab_checkpoints) - lets the frontend refresh its
                    # self-progress checklist only when something changed,
                    # instead of polling /api/my-progress on every message.
                    "labs_matched": sorted(labs_matched),
                    "tools_used": total_tools_used,
                    "te_available": bool(te_token),
                    "meraki_available": bool(meraki_token),
                    "splunk_available": bool(splunk_url),
                    # None if Splunk AO telemetry is disabled/unavailable -
                    # frontend must hide the feedback buttons in that case.
                    "feedback_id": ao_last_span_id,
                    # Cumulative tokens used by this student across the whole
                    # lab so far (None if the DynamoDB write failed - frontend
                    # should leave its last-known badge value as-is in that
                    # case rather than treating it as zero).
                    "tokens_used_total": tokens_used_total,
                    "token_budget": STUDENT_TOKEN_BUDGET,
                    # True if this turn hit the wall-clock budget or iteration cap
                    # with a tool call still pending. Frontend auto-continues (see
                    # lab.html) rather than showing this as a dead end to the
                    # student.
                    "truncated": truncated
                }) + "\n"
            except Exception as e:
                logger.error(f"Error streaming chat response for {email}: {e}")
                yield "ERROR:" + json.dumps({'error': 'Internal server error'}) + "\n"
            finally:
                # Safety net for any exit path above that didn't already shut
                # this down - shutdown(wait=False) is cheap and idempotent,
                # and leaving a per-request single-worker pool running forever
                # would leak one OS thread per chat request.
                ao_pool.shutdown(wait=False)

        return Response(
            stream_with_context(generate()),
            mimetype='text/plain',
            headers={'X-Accel-Buffering': 'no', 'Cache-Control': 'no-cache'}
        )

    except Exception as e:
        logger.error(f"Error in chat endpoint: {e}")
        return jsonify({'error': 'Internal server error'}), 500


# ============================================================================
# Student Management Routes (Proctor Portal)
# ============================================================================

@app.route('/admin/students')
@login_required
def admin_students():
    """Proctor portal for managing students."""
    # Only allow if user is a proctor (hardcoded for now, could use DynamoDB)
    user_email = session.get('user_email', '')
    if not _is_proctor(user_email):
        return jsonify({'error': 'Access denied - proctor access required'}), 403
    
    resp = make_response(render_template(
        'admin_students.html', email=user_email,
        is_super_admin=(user_email.strip().lower() == SUPER_ADMIN_EMAIL.lower()),
        splunk_ao_url=splunk_ao_telemetry.get_console_url(),
        splunk_ao_dashboard_url=splunk_ao_telemetry.get_dashboard_url()
    ))
    # This page changes frequently during active development; make sure
    # browsers never serve a stale cached copy of the buttons/JS.
    resp.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    return resp


@app.route('/admin/progress')
@login_required
def admin_progress():
    """Proctor portal: live lab-progress dashboard across all students."""
    user_email = session.get('user_email', '')
    if not _is_proctor(user_email):
        return jsonify({'error': 'Access denied - proctor access required'}), 403

    return render_template(
        'admin_progress.html', email=user_email,
        splunk_ao_url=splunk_ao_telemetry.get_console_url(),
        splunk_ao_dashboard_url=splunk_ao_telemetry.get_dashboard_url()
    )


@app.route('/api/admin/progress', methods=['GET'])
@login_required
def api_admin_progress():
    """Live lab-progress data for every student, merging Cognito's user list
    with the activity signals recorded from the chat endpoint. Students who
    haven't logged in yet still show up (from Cognito) with zero progress;
    students who've never sent a chat message but only saved credentials
    still show their connection status."""
    user_email = session.get('user_email', '')
    if not _is_proctor(user_email):
        return jsonify({'error': 'Access denied'}), 403

    try:
        progress_by_email = get_progress_summary()

        users = []
        pagination_token = None
        while True:
            kwargs = {'UserPoolId': os.getenv('COGNITO_USER_POOL_ID'), 'Limit': 60}
            if pagination_token:
                kwargs['PaginationToken'] = pagination_token
            response = cognito_client.list_users(**kwargs)
            users.extend(response.get('Users', []))
            pagination_token = response.get('PaginationToken')
            if not pagination_token:
                break

        proctor_emails = set(_get_proctor_emails())
        students = []
        for user in users:
            email = next((attr['Value'] for attr in user['Attributes'] if attr['Name'] == 'email'), '')
            if not email:
                continue
            email_l = email.lower()
            if email_l in proctor_emails:
                continue  # proctors don't have "lab progress" to track

            first_name = next((attr['Value'] for attr in user['Attributes'] if attr['Name'] == 'given_name'), '')
            last_name = next((attr['Value'] for attr in user['Attributes'] if attr['Name'] == 'family_name'), '')

            # Cognito's UserStatus tells us something the activity-based
            # progress % can't: FORCE_CHANGE_PASSWORD means this student has
            # NEVER completed a single login - they're not "slow", they're
            # locked out (temp password never used, or lost/never received).
            # Caught live on 2026-09-29: a student sat at 0% for most of a
            # class because of exactly this, indistinguishable in the old
            # dashboard from someone who was just behind. "Forgot password"
            # doesn't fix it either (Cognito blocks that flow for accounts
            # in this state) - the fix is a proctor-triggered resend, so
            # this needs to be obvious at a glance, not inferred from a %.
            cognito_status = user.get('UserStatus', '')
            never_logged_in = cognito_status == 'FORCE_CHANGE_PASSWORD'

            p = progress_by_email.get(email_l, {})
            labs_completed = p.get('labs_completed', [])
            required_done = [c for c in labs_completed if c in REQUIRED_CHECKPOINTS]
            percent = round(100 * len(required_done) / len(REQUIRED_CHECKPOINTS)) if REQUIRED_CHECKPOINTS else 0

            students.append({
                'email': email,
                'first_name': first_name,
                'last_name': last_name,
                'te_connected': p.get('te_connected', False),
                'meraki_connected': p.get('meraki_connected', False),
                'splunk_connected': p.get('splunk_connected', False),
                'labs_completed': labs_completed,
                'chat_message_count': p.get('chat_message_count', 0),
                'last_active_at': p.get('last_active_at'),
                'prospect_count': p.get('prospect_count', 0),
                'total_tokens': p.get('total_tokens', 0),
                'percent_complete': percent,
                'cognito_status': cognito_status,
                'never_logged_in': never_logged_in
            })

        # Never-logged-in students float to the very top (they need a
        # proctor action, not just patience), then least progress first.
        students.sort(key=lambda s: (not s['never_logged_in'], s['percent_complete'], -(s['last_active_at'] or 0)))

        return jsonify({
            'status': 'success',
            'checkpoints': LAB_CHECKPOINTS,
            'required_checkpoints': REQUIRED_CHECKPOINTS,
            'count': len(students),
            'students': students
        })

    except Exception as e:
        logger.error(f"Error building progress dashboard: {str(e)}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/feedback', methods=['POST'])
@login_required
def api_submit_feedback():
    """Capture a student's reply to the end-of-module feedback nudge (see
    maybeShowFeedbackNudge in lab.html). Student-facing, fire-and-forget
    from the client - failures here should never surface as a chat error,
    since the student's real conversation already succeeded by the time
    this fires."""
    user_email = session.get('user_email', '')
    try:
        data = request.get_json(force=True) or {}
        text = (data.get('text') or '').strip()
        checkpoint_id = data.get('checkpoint_id') or ''
        module = LAB_CHECKPOINTS.get(checkpoint_id, {}).get('module', '')
        if not text:
            return jsonify({'error': 'No feedback text provided'}), 400

        record_feedback(user_email, checkpoint_id, module, text)
        return jsonify({'status': 'success'})
    except Exception as e:
        logger.warning(f"Failed to record feedback for {user_email}: {e}")
        # Best-effort feature - don't make this look like a hard failure to the student.
        return jsonify({'status': 'success'})


@app.route('/api/admin/feedback', methods=['GET'])
@login_required
def api_admin_feedback():
    """Proctor-facing view of every end-of-module feedback reply students
    have left, newest first - the actual delivery mechanism for the
    feedback nudge shown in chat."""
    user_email = session.get('user_email', '')
    if not _is_proctor(user_email):
        return jsonify({'error': 'Access denied'}), 403

    try:
        feedback = get_all_feedback()
        return jsonify({'status': 'success', 'count': len(feedback), 'feedback': feedback})
    except Exception as e:
        logger.error(f"Error listing feedback: {str(e)}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/admin/message-ratings', methods=['GET'])
@login_required
def api_admin_message_ratings():
    """Proctor-facing view of every thumbs up/down a student has given on
    an individual chat response, newest first."""
    user_email = session.get('user_email', '')
    if not _is_proctor(user_email):
        return jsonify({'error': 'Access denied'}), 403

    try:
        ratings = get_all_message_ratings()
        return jsonify({'status': 'success', 'count': len(ratings), 'ratings': ratings})
    except Exception as e:
        logger.error(f"Error listing message ratings: {str(e)}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/admin/prospects', methods=['GET'])
@login_required
def api_admin_prospects():
    """Sales-lead register: every prospect/company name students researched
    during the ThousandEyes LAB 1 ServiceFinder exercise, with the URLs they
    tested and which student ran it, newest first."""
    user_email = session.get('user_email', '')
    if not _is_proctor(user_email):
        return jsonify({'error': 'Access denied'}), 403

    try:
        prospects = get_all_prospects()
        return jsonify({'status': 'success', 'count': len(prospects), 'prospects': prospects})
    except Exception as e:
        logger.error(f"Error listing prospects: {str(e)}")
        return jsonify({'error': str(e)}), 500


# Hardcoded super-admin — always a proctor, can never be deleted or demoted
# via the web UI, regardless of what PROCTOR_EMAILS contains. This is a
# deliberate backstop so a misconfigured/emptied PROCTOR_EMAILS list can't
# lock everyone (including the account owner) out of admin access.
SUPER_ADMIN_EMAIL = 'sceddy@cisco.com'


def _get_proctor_emails() -> list:
    """Current proctor emails, always including the super admin."""
    raw = os.getenv('PROCTOR_EMAILS', '')
    emails = {e.strip().lower() for e in raw.split(',') if e.strip()}
    emails.add(SUPER_ADMIN_EMAIL.lower())
    return sorted(emails)


def _is_proctor(user_email: str) -> bool:
    return (user_email or '').strip().lower() in _get_proctor_emails()


def _read_dotenv(path: str = '.env') -> dict:
    env_content = {}
    if not os.path.exists(path):
        return env_content
    with open(path, 'r') as f:
        for line in f:
            if '=' in line and not line.startswith('#'):
                key, val = line.strip().split('=', 1)
                env_content[key] = val
    return env_content


def _write_dotenv(env_content: dict, path: str = '.env') -> None:
    """Write non-secret config to `.env`. Password/API-key keys stay in
    Secrets Manager when APP_SECRETS_NAME is set, so they are omitted here
    and cannot be written back to disk by settings or proctor-list edits."""
    skip = SECRET_KEYS if os.getenv('APP_SECRETS_NAME') else frozenset()
    with open(path, 'w') as f:
        for key, val in env_content.items():
            if key in skip:
                continue
            f.write(f"{key}={val}\n")


def _persist_proctor_emails(emails: list) -> None:
    """Write PROCTOR_EMAILS back to .env and update the current process's
    environment so this worker sees the change immediately. Other Gunicorn
    workers won't see it until Flask is restarted, so callers should trigger
    a restart after calling this (see /api/admin/proctors/add and /delete).
    """
    # Never persist the super admin into the file-based list; it's implicit.
    emails = [e for e in emails if e.lower() != SUPER_ADMIN_EMAIL.lower()]
    value = ','.join(emails)

    env_content = _read_dotenv()
    env_content['PROCTOR_EMAILS'] = value
    _write_dotenv(env_content)
    os.environ['PROCTOR_EMAILS'] = value


def _restart_flask_service() -> None:
    """Best-effort restart so all Gunicorn workers pick up an env change."""
    import subprocess
    try:
        subprocess.run(['/usr/bin/sudo', '/usr/bin/systemctl', 'restart', 'flask-app'], timeout=10)
    except Exception as e:
        logger.warning(f"Could not restart flask-app service: {e}")


def _create_cognito_student(email: str, first_name: str = '', last_name: str = '') -> None:
    """
    Create a single student user in Cognito and let Cognito email the
    temporary password via SES (do NOT suppress the message).

    Why: accounts land in FORCE_CHANGE_PASSWORD after admin_create_user, and
    Cognito refuses to run the "Forgot password" flow for accounts in that
    state ("User password cannot be reset in the current state"). If the
    invite email is suppressed, the user has no way to ever learn their
    temporary password and is permanently locked out until an admin manually
    resets it. So the invite email is the only path in for a brand new
    account - it must be sent.

    Raises the underlying boto3 exception on failure so callers can classify it
    (e.g. UsernameExistsException vs. other errors).
    """
    cognito_client.admin_create_user(
        UserPoolId=os.getenv('COGNITO_USER_POOL_ID'),
        Username=email,
        UserAttributes=[
            {'Name': 'email', 'Value': email},
            {'Name': 'email_verified', 'Value': 'true'},
            {'Name': 'given_name', 'Value': first_name},
            {'Name': 'family_name', 'Value': last_name}
        ],
        DesiredDeliveryMediums=['EMAIL']
    )


def _disable_cognito_user(email: str) -> None:
    """Soft-disable a student's login (Cognito AdminDisableUser). Their
    Cognito account, DynamoDB credentials, and activity history are all
    left completely intact - they just can't sign in until re-enabled.
    This is the "class is complete" action, distinct from deleting a
    student or tearing down their ThousandEyes resources."""
    cognito_client.admin_disable_user(
        UserPoolId=os.getenv('COGNITO_USER_POOL_ID'),
        Username=email
    )


def _enable_cognito_user(email: str) -> None:
    """Re-enable a previously soft-disabled student login."""
    cognito_client.admin_enable_user(
        UserPoolId=os.getenv('COGNITO_USER_POOL_ID'),
        Username=email
    )


def _parse_students_csv(file) -> list:
    import io
    import csv
    stream = io.StringIO(file.stream.read().decode('UTF-8'))
    reader = csv.DictReader(stream)
    return [
        {
            'email': (row.get('email') or '').strip(),
            'first_name': (row.get('first_name') or '').strip(),
            'last_name': (row.get('last_name') or '').strip(),
        }
        for row in reader
    ]


def _parse_students_excel(file) -> list:
    from openpyxl import load_workbook
    wb = load_workbook(file.stream, read_only=True, data_only=True)
    sheet = wb[wb.sheetnames[0]]

    rows_iter = sheet.iter_rows(values_only=True)
    header = [str(h).strip().lower() if h else '' for h in next(rows_iter, [])]

    def col_index(*names):
        for name in names:
            if name in header:
                return header.index(name)
        return None

    email_idx = col_index('email', 'e-mail', 'email address')
    first_idx = col_index('first_name', 'first name', 'firstname')
    last_idx = col_index('last_name', 'last name', 'lastname')

    if email_idx is None:
        raise ValueError("Spreadsheet must have an 'email' column header in the first row")

    students = []
    for row in rows_iter:
        if row is None or email_idx >= len(row):
            continue
        email = str(row[email_idx] or '').strip()
        if not email:
            continue
        first_name = str(row[first_idx]).strip() if first_idx is not None and first_idx < len(row) and row[first_idx] else ''
        last_name = str(row[last_idx]).strip() if last_idx is not None and last_idx < len(row) and row[last_idx] else ''
        students.append({'email': email, 'first_name': first_name, 'last_name': last_name})

    return students


@app.route('/api/admin/students/upload', methods=['POST'])
@login_required
def upload_students_csv():
    """Upload and create students from a CSV or Excel (.xlsx/.xls) file.

    Restricted to the super admin only: registration is now meant to go
    through the per-class QR code join flow, so bulk CSV/Excel import is a
    legacy/break-glass path rather than something every proctor needs."""
    user_email = session.get('user_email', '')
    if user_email.strip().lower() != SUPER_ADMIN_EMAIL.lower():
        return jsonify({'error': 'Bulk import is restricted to the super admin - use the per-class QR code to register students instead.'}), 403

    if 'file' not in request.files:
        return jsonify({'error': 'No file provided'}), 400

    file = request.files['file']
    if not file or file.filename == '':
        return jsonify({'error': 'No file selected'}), 400

    filename_lower = file.filename.lower()
    try:
        if filename_lower.endswith('.csv'):
            students = _parse_students_csv(file)
        elif filename_lower.endswith('.xlsx') or filename_lower.endswith('.xls'):
            students = _parse_students_excel(file)
        else:
            return jsonify({'error': 'File must be CSV or Excel (.xlsx/.xls) format'}), 400
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        logger.error(f"Error parsing student file: {str(e)}")
        return jsonify({'error': f'Could not read file: {type(e).__name__}'}), 400

    created = 0
    failed = 0
    errors = []

    for student in students:
        email = student['email']
        if not email:
            failed += 1
            errors.append('Empty email in row')
            continue

        try:
            _create_cognito_student(email, student['first_name'], student['last_name'])
            created += 1
        except cognito_client.exceptions.UsernameExistsException:
            failed += 1
            errors.append(f'{email}: User already exists')
        except Exception as e:
            failed += 1
            errors.append(f'{email}: {str(e)}')

    return jsonify({
        'status': 'success',
        'created': created,
        'failed': failed,
        'errors': errors[:10]  # Return first 10 errors
    })


@app.route('/api/admin/students/add', methods=['POST'])
@login_required
def add_single_student():
    """Create a single student account from the proctor portal form."""
    user_email = session.get('user_email', '')
    if not _is_proctor(user_email):
        return jsonify({'error': 'Access denied'}), 403

    data = request.json or {}
    email = (data.get('email') or '').strip()
    first_name = (data.get('first_name') or '').strip()
    last_name = (data.get('last_name') or '').strip()

    if not email or '@' not in email:
        return jsonify({'error': 'A valid email address is required'}), 400

    try:
        _create_cognito_student(email, first_name, last_name)
        return jsonify({'status': 'success', 'email': email})
    except cognito_client.exceptions.UsernameExistsException:
        return jsonify({'error': f'{email} already exists'}), 409
    except Exception as e:
        logger.error(f"Error creating student {email}: {str(e)}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/admin/students/list', methods=['GET'])
@login_required
def list_students():
    """List all students in Cognito."""
    user_email = session.get('user_email', '')
    if not _is_proctor(user_email):
        return jsonify({'error': 'Access denied'}), 403
    
    try:
        users = []
        pagination_token = None
        while True:
            kwargs = {'UserPoolId': os.getenv('COGNITO_USER_POOL_ID'), 'Limit': 60}
            if pagination_token:
                kwargs['PaginationToken'] = pagination_token
            response = cognito_client.list_users(**kwargs)
            users.extend(response.get('Users', []))
            pagination_token = response.get('PaginationToken')
            if not pagination_token:
                break

        # Build a class_id -> human-readable name lookup once, rather than
        # hitting the small Classes table per-student.
        try:
            class_names = {c['class_id']: c.get('name') or c['class_id'] for c in list_classes()}
        except Exception as e:
            logger.warning(f"Could not load class names: {e}")
            class_names = {}

        students = []
        for user in users:
            email = next((attr['Value'] for attr in user['Attributes'] if attr['Name'] == 'email'), '')
            first_name = next((attr['Value'] for attr in user['Attributes'] if attr['Name'] == 'given_name'), '')
            last_name = next((attr['Value'] for attr in user['Attributes'] if attr['Name'] == 'family_name'), '')

            # Best-effort: a missing/broken credentials row shouldn't break the
            # whole list, just show everything as not-connected for that row.
            try:
                creds = get_user_credentials(email) if email else {}
            except Exception as e:
                logger.warning(f"Could not load credential status for {email}: {e}")
                creds = {}

            class_id = creds.get('class_id')

            students.append({
                'email': email,
                'first_name': first_name,
                'last_name': last_name,
                'created': str(user['UserCreateDate']),
                'status': user['UserStatus'],
                'enabled': user.get('Enabled', True),
                'te_connected': bool(creds.get('te_connected')),
                'meraki_connected': bool(creds.get('meraki_connected')),
                'splunk_connected': bool(creds.get('splunk_connected')),
                'company': creds.get('company'),
                'class_id': class_id,
                'class_name': class_names.get(class_id, class_id) if class_id else ''
            })
        
        return jsonify({
            'status': 'success',
            'count': len(students),
            'students': students
        })
    
    except Exception as e:
        logger.error(f"Error listing students: {str(e)}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/admin/students/delete-all', methods=['POST'])
@login_required
def delete_all_students():
    """Delete all students from Cognito. Proctors (and the super admin) are
    never deleted by this — they're accounts that persist across cohorts."""
    user_email = session.get('user_email', '')
    if not _is_proctor(user_email):
        return jsonify({'error': 'Access denied'}), 403

    proctor_emails = set(_get_proctor_emails())

    try:
        users = []
        pagination_token = None
        while True:
            kwargs = {'UserPoolId': os.getenv('COGNITO_USER_POOL_ID'), 'Limit': 60}
            if pagination_token:
                kwargs['PaginationToken'] = pagination_token
            response = cognito_client.list_users(**kwargs)
            users.extend(response.get('Users', []))
            pagination_token = response.get('PaginationToken')
            if not pagination_token:
                break

        deleted = 0
        skipped = 0
        for user in users:
            email = next((attr['Value'] for attr in user['Attributes'] if attr['Name'] == 'email'), '')
            if email.strip().lower() in proctor_emails:
                skipped += 1
                continue
            try:
                cognito_client.admin_delete_user(
                    UserPoolId=os.getenv('COGNITO_USER_POOL_ID'),
                    Username=user['Username']
                )
                deleted += 1
            except Exception as e:
                logger.warning(f"Failed to delete user {user['Username']}: {str(e)}")
        
        return jsonify({
            'status': 'success',
            'deleted': deleted,
            'skipped_proctors': skipped
        })
    
    except Exception as e:
        logger.error(f"Error deleting students: {str(e)}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/admin/students/disable-all', methods=['POST'])
@login_required
def disable_all_students():
    """Soft-disable Cognito login for every current student. Proctors (and
    the super admin) are never touched by this. Unlike delete-all, this
    keeps every student's Cognito account, credentials, and activity
    history intact - it only blocks sign-in, and can be undone per-student
    (or by re-running this) at any time."""
    user_email = session.get('user_email', '')
    if not _is_proctor(user_email):
        return jsonify({'error': 'Access denied'}), 403

    proctor_emails = set(_get_proctor_emails())

    try:
        users = []
        pagination_token = None
        while True:
            kwargs = {'UserPoolId': os.getenv('COGNITO_USER_POOL_ID'), 'Limit': 60}
            if pagination_token:
                kwargs['PaginationToken'] = pagination_token
            response = cognito_client.list_users(**kwargs)
            users.extend(response.get('Users', []))
            pagination_token = response.get('PaginationToken')
            if not pagination_token:
                break

        disabled = 0
        skipped = 0
        failed = []
        for user in users:
            email = next((attr['Value'] for attr in user['Attributes'] if attr['Name'] == 'email'), '')
            if not email:
                continue
            if email.strip().lower() in proctor_emails:
                skipped += 1
                continue
            try:
                _disable_cognito_user(email)
                set_disabled(email, True)
                disabled += 1
            except Exception as e:
                logger.warning(f"Failed to disable user {email}: {str(e)}")
                failed.append(email)

        return jsonify({
            'status': 'success',
            'disabled': disabled,
            'skipped_proctors': skipped,
            'failed': failed,
        })

    except Exception as e:
        logger.error(f"Error disabling all students: {str(e)}")
        return jsonify({'error': str(e)}), 500


# ============================================================================
# Proctor Management Routes (proctors only)
# ============================================================================

@app.route('/api/admin/proctors/list', methods=['GET'])
@login_required
def list_proctors():
    """List current proctor emails."""
    user_email = session.get('user_email', '')
    if not _is_proctor(user_email):
        return jsonify({'error': 'Access denied'}), 403

    proctors = [
        {'email': email, 'is_super_admin': email.lower() == SUPER_ADMIN_EMAIL.lower()}
        for email in _get_proctor_emails()
    ]
    return jsonify({'status': 'success', 'proctors': proctors})


@app.route('/api/admin/proctors/add', methods=['POST'])
@login_required
def add_proctor():
    """Promote/create a proctor account. Only existing proctors can do this.

    Creates a Cognito login for the new proctor (if one doesn't already
    exist) and adds their email to the protected PROCTOR_EMAILS list, then
    restarts Flask so every worker sees the updated proctor list.
    """
    user_email = session.get('user_email', '')
    if not _is_proctor(user_email):
        return jsonify({'error': 'Access denied'}), 403

    data = request.json or {}
    new_email = (data.get('email') or '').strip()
    first_name = (data.get('first_name') or '').strip()
    last_name = (data.get('last_name') or '').strip()

    if not new_email or '@' not in new_email:
        return jsonify({'error': 'A valid email address is required'}), 400

    if new_email.strip().lower() == SUPER_ADMIN_EMAIL.lower():
        return jsonify({'error': f'{SUPER_ADMIN_EMAIL} is already the permanent super admin'}), 400

    # Create their Cognito login if they don't already have one (e.g.
    # promoting an existing student just needs the PROCTOR_EMAILS update).
    try:
        _create_cognito_student(new_email, first_name, last_name)
    except cognito_client.exceptions.UsernameExistsException:
        pass
    except Exception as e:
        logger.error(f"Error creating proctor account {new_email}: {str(e)}")
        return jsonify({'error': str(e)}), 500

    current = set(_get_proctor_emails())
    current.add(new_email.strip().lower())
    _persist_proctor_emails(sorted(current))

    logger.info(f"Proctor {new_email} added by {user_email}")
    _restart_flask_service()

    return jsonify({
        'status': 'success',
        'message': f'{new_email} is now a proctor. Flask is restarting to apply it everywhere.'
    })


@app.route('/api/admin/proctors/delete', methods=['POST'])
@login_required
def delete_proctor():
    """Remove proctor status and delete the account. The super admin can
    never be removed this way."""
    user_email = session.get('user_email', '')
    if not _is_proctor(user_email):
        return jsonify({'error': 'Access denied'}), 403

    data = request.json or {}
    target_email = (data.get('email') or '').strip()

    if not target_email:
        return jsonify({'error': 'email is required'}), 400

    if target_email.strip().lower() == SUPER_ADMIN_EMAIL.lower():
        return jsonify({'error': f'{SUPER_ADMIN_EMAIL} can never be removed'}), 403

    current = set(_get_proctor_emails())
    current.discard(target_email.strip().lower())
    _persist_proctor_emails(sorted(current))

    try:
        cognito_client.admin_delete_user(
            UserPoolId=os.getenv('COGNITO_USER_POOL_ID'),
            Username=target_email
        )
    except Exception as e:
        logger.warning(f"Could not delete Cognito user for removed proctor {target_email}: {e}")

    logger.info(f"Proctor {target_email} removed by {user_email}")
    _restart_flask_service()

    return jsonify({
        'status': 'success',
        'message': f'{target_email} is no longer a proctor. Flask is restarting to apply it everywhere.'
    })


@app.route('/api/admin/students/<path:target_email>/disable', methods=['POST'])
@login_required
def disable_student(target_email):
    """Soft-disable one student's login. Keeps their Cognito account,
    credentials, and activity history intact - only blocks sign-in."""
    user_email = session.get('user_email', '')
    if not _is_proctor(user_email):
        return jsonify({'error': 'Access denied'}), 403
    try:
        _disable_cognito_user(target_email)
        set_disabled(target_email, True)
        return jsonify({'status': 'success'})
    except Exception as e:
        logger.error(f"Error disabling student {target_email}: {str(e)}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/admin/students/<path:target_email>/enable', methods=['POST'])
@login_required
def enable_student(target_email):
    """Re-enable a previously soft-disabled student login."""
    user_email = session.get('user_email', '')
    if not _is_proctor(user_email):
        return jsonify({'error': 'Access denied'}), 403
    try:
        _enable_cognito_user(target_email)
        set_disabled(target_email, False)
        return jsonify({'status': 'success'})
    except Exception as e:
        logger.error(f"Error enabling student {target_email}: {str(e)}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/admin/students/<path:target_email>/reset-password', methods=['POST'])
@login_required
def reset_student_password(target_email):
    """Kick off a password reset for one student.

    Cognito's AdminResetUserPassword (and the student's own 'Forgot
    password' link) only work once an account has a real password set -
    i.e. status CONFIRMED. A student who never completed their very first
    sign-in is still in FORCE_CHANGE_PASSWORD, has no password to
    reset/forget yet, and Cognito rejects both APIs with
    'User password cannot be reset in the current state'. For that case we
    instead resend their original invite email, which hands them a fresh
    temporary password to sign in with for the first time.

    Either way, we never see or set the password ourselves - Cognito
    generates and emails it directly to the student."""
    user_email = session.get('user_email', '')
    if not _is_proctor(user_email):
        return jsonify({'error': 'Access denied'}), 403
    try:
        user = cognito_client.admin_get_user(
            UserPoolId=os.getenv('COGNITO_USER_POOL_ID'),
            Username=target_email
        )
        user_status = user.get('UserStatus')

        if user_status == 'FORCE_CHANGE_PASSWORD':
            # Never completed first sign-in - resend the original invite
            # (a brand new temp password) instead of a reset, since
            # there's no real password yet to reset.
            cognito_client.admin_create_user(
                UserPoolId=os.getenv('COGNITO_USER_POOL_ID'),
                Username=target_email,
                MessageAction='RESEND',
                DesiredDeliveryMediums=['EMAIL']
            )
            return jsonify({
                'status': 'success',
                'method': 'resent_invite',
                'message': 'This student never completed their first sign-in, so we resent their original invite email with a fresh temporary password instead.'
            })

        cognito_client.admin_reset_user_password(
            UserPoolId=os.getenv('COGNITO_USER_POOL_ID'),
            Username=target_email
        )
        return jsonify({'status': 'success', 'method': 'reset'})
    except cognito_client.exceptions.UserNotFoundException:
        return jsonify({'error': 'Student not found'}), 404
    except Exception as e:
        logger.error(f"Error resetting password for {target_email}: {str(e)}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/admin/students/<path:target_email>/delete', methods=['POST'])
@login_required
def delete_student(target_email):
    """Permanently delete one student's Cognito login. Their encrypted
    credentials row in DynamoDB is left as-is (keyed by email, harmless if
    orphaned - re-adding the same email later just re-enters it normally),
    matching how Delete All Students has always behaved. Proctors (and the
    super admin) can never be deleted through this route - remove proctor
    status first via the Proctors section if that's really the intent."""
    user_email = session.get('user_email', '')
    if not _is_proctor(user_email):
        return jsonify({'error': 'Access denied'}), 403

    if target_email.strip().lower() in set(_get_proctor_emails()):
        return jsonify({'error': 'This account is a proctor - remove proctor status first in the Proctors section below.'}), 403

    try:
        cognito_client.admin_delete_user(
            UserPoolId=os.getenv('COGNITO_USER_POOL_ID'),
            Username=target_email
        )
        return jsonify({'status': 'success'})
    except cognito_client.exceptions.UserNotFoundException:
        return jsonify({'error': 'Student not found'}), 404
    except Exception as e:
        logger.error(f"Error deleting student {target_email}: {str(e)}")
        return jsonify({'error': str(e)}), 500


# ============================================================================
# Class Scheduling Routes (Proctor Portal)
# ============================================================================
#
# A "class" is a scheduled session (name, date, location) with its own
# unique QR/join link. Students self-register into a specific class by
# scanning its QR code - see the public /join/<token> routes below. Once a
# class is complete, a proctor can soft-disable every enrolled student's
# login in one click, and/or tear down each student's auto-provisioned
# ThousandEyes Account Group/user as a separate, explicit, destructive
# action.
#
# ThousandEyes auto-provisioning uses the super admin's OWN personal
# ThousandEyes token (the same one saved on their Credentials page) rather
# than a separate service-account credential in .env - there is
# deliberately no THOUSANDEYES_ADMIN_TOKEN env var. Every call is further
# hard-locked to a single named ThousandEyes organization
# (thousandeyes_admin.REQUIRED_ORG_NAME) - see thousandeyes_admin.py.
# ============================================================================

def _get_te_admin_token() -> Optional[str]:
    """The ThousandEyes token used to drive auto-provisioning: always the
    super admin's own stored personal token, never a per-request or
    per-proctor token. Returns None if the super admin hasn't saved one on
    their own Credentials page."""
    try:
        creds = get_user_credentials(SUPER_ADMIN_EMAIL)
        return creds.get('te_token')
    except Exception as e:
        logger.warning(f"Could not load super admin's ThousandEyes token: {e}")
        return None


@app.route('/admin/classes')
@login_required
def admin_classes():
    """Proctor portal for scheduling classes and managing rosters."""
    user_email = session.get('user_email', '')
    if not _is_proctor(user_email):
        return jsonify({'error': 'Access denied - proctor access required'}), 403
    return render_template(
        'admin_classes.html', email=user_email,
        te_admin_configured=thousandeyes_admin.is_org_token(_get_te_admin_token()),
        te_admin_org_name=thousandeyes_admin.REQUIRED_ORG_NAME,
        workshops_enabled=_workshops_enabled(),
    )


@app.route('/api/admin/classes', methods=['GET'])
@login_required
def api_list_classes():
    user_email = session.get('user_email', '')
    if not _is_proctor(user_email):
        return jsonify({'error': 'Access denied'}), 403
    try:
        classes = list_classes()
        for c in classes:
            try:
                c['enrolled_count'] = len(list_credentials_by_class(c['class_id']))
            except Exception as e:
                logger.warning(f"Could not count roster for class {c.get('class_id')}: {e}")
                c['enrolled_count'] = None
        return jsonify({'status': 'success', 'classes': classes, 'workshops_enabled': _workshops_enabled()})
    except Exception as e:
        logger.error(f"Error listing classes: {str(e)}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/admin/classes', methods=['POST'])
@login_required
def api_create_class():
    user_email = session.get('user_email', '')
    if not _is_proctor(user_email):
        return jsonify({'error': 'Access denied'}), 403

    data = request.json or {}
    name = (data.get('name') or '').strip()
    location = (data.get('location') or '').strip()
    class_date = (data.get('class_date') or '').strip()
    track = normalize_track(data.get('track'))
    if not _workshops_enabled():
        track = "aiday"

    if not name:
        return jsonify({'error': 'Class name is required'}), 400

    class_id = secrets.token_hex(8)
    join_token = secrets.token_urlsafe(24)

    try:
        create_class(class_id, name, location, class_date, join_token, user_email, track=track)
        join_url = f"{APP_URL}/join/{join_token}"
        # The class location is the survey event name. SharePoint stores it as
        # plain text, so creating the class is enough for future submits.
        return jsonify({
            'status': 'success',
            'class_id': class_id,
            'join_url': join_url,
            'track': track,
            'survey_event': location,
        })
    except Exception as e:
        logger.error(f"Error creating class: {str(e)}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/admin/classes/<class_id>', methods=['DELETE'])
@login_required
def api_delete_class(class_id):
    """Delete a class record. Does NOT touch enrolled students' Cognito
    accounts, credentials, or ThousandEyes resources - use the disable/
    TE-cleanup actions first if that's what you actually want."""
    user_email = session.get('user_email', '')
    if not _is_proctor(user_email):
        return jsonify({'error': 'Access denied'}), 403
    try:
        delete_class(class_id)
        return jsonify({'status': 'success'})
    except Exception as e:
        logger.error(f"Error deleting class {class_id}: {str(e)}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/admin/classes/<class_id>/qr', methods=['GET'])
@login_required
def api_class_qr(class_id):
    """Return a PNG QR code encoding this class's public join URL, for the
    proctor to display/print/project."""
    user_email = session.get('user_email', '')
    if not _is_proctor(user_email):
        return jsonify({'error': 'Access denied'}), 403

    cls = get_class(class_id)
    if not cls:
        return jsonify({'error': 'Class not found'}), 404

    import io
    import qrcode

    join_url = f"{APP_URL}/join/{cls['join_token']}"
    img = qrcode.make(join_url, box_size=10, border=2)
    buf = io.BytesIO()
    img.save(buf, format='PNG')
    buf.seek(0)
    return send_file(buf, mimetype='image/png')


@app.route('/api/admin/classes/<class_id>/roster', methods=['GET'])
@login_required
def api_class_roster(class_id):
    user_email = session.get('user_email', '')
    if not _is_proctor(user_email):
        return jsonify({'error': 'Access denied'}), 403
    cls = get_class(class_id)
    if not cls:
        return jsonify({'error': 'Class not found'}), 404
    try:
        roster = list_credentials_by_class(class_id)
        return jsonify({'status': 'success', 'class': cls, 'roster': roster})
    except Exception as e:
        logger.error(f"Error loading roster for class {class_id}: {str(e)}")
        return jsonify({'error': str(e)}), 500


def _proctor_workshop_class(class_id: str):
    """Return (cls, error_response) for workshop-only proctor actions."""
    cls = get_class(class_id)
    if not cls:
        return None, (jsonify({'error': 'Class not found'}), 404)
    if not is_workshop(class_track(cls)):
        return None, (jsonify({'error': 'This class is AI Day — workshop controls do not apply'}), 400)
    if not _workshops_enabled():
        return None, (jsonify({'error': 'Workshops are disabled (WORKSHOP_ENABLED). AI Day is unaffected.'}), 503)
    return cls, None


@app.route('/api/admin/classes/<class_id>/workshop/fire', methods=['POST'])
@login_required
def api_workshop_fire(class_id):
    user_email = session.get('user_email', '')
    if not _is_proctor(user_email):
        return jsonify({'error': 'Access denied'}), 403
    cls, err = _proctor_workshop_class(class_id)
    if err:
        return err
    scenario = (request.get_json(silent=True) or {}).get('scenario')
    if not scenario:
        return jsonify({'error': 'scenario is required'}), 400
    roster = list_credentials_by_class(class_id)
    fired = []
    errors = []
    for student in roster:
        pod = student.get('pod')
        if not pod:
            continue
        try:
            fire_scenario(int(pod), scenario)
            fired.append({'email': student['email'], 'pod': int(pod)})
        except Exception as e:
            errors.append({'email': student.get('email'), 'error': str(e)})
    logger.info("Proctor %s fired %s on class %s (%s pods)", user_email, scenario, class_id, len(fired))
    return jsonify({'status': 'success', 'scenario': scenario, 'fired': fired, 'errors': errors})


@app.route('/api/admin/classes/<class_id>/workshop/reset', methods=['POST'])
@login_required
def api_workshop_reset(class_id):
    user_email = session.get('user_email', '')
    if not _is_proctor(user_email):
        return jsonify({'error': 'Access denied'}), 403
    cls, err = _proctor_workshop_class(class_id)
    if err:
        return err
    roster = list_credentials_by_class(class_id)
    reset = []
    for student in roster:
        pod = student.get('pod')
        if not pod:
            continue
        reset_pod(int(pod))
        reset.append({'email': student['email'], 'pod': int(pod)})
    logger.info("Proctor %s reset class %s (%s pods)", user_email, class_id, len(reset))
    return jsonify({'status': 'success', 'reset': reset})


@app.route('/api/admin/classes/<class_id>/disable', methods=['POST'])
@login_required
def api_disable_class(class_id):
    """Soft-disable Cognito login for every student enrolled in this class
    ('the class is complete'). Credentials, activity history, and
    ThousandEyes resources are all left untouched - use the separate
    TE-cleanup action if you also want those torn down."""
    user_email = session.get('user_email', '')
    if not _is_proctor(user_email):
        return jsonify({'error': 'Access denied'}), 403
    cls = get_class(class_id)
    if not cls:
        return jsonify({'error': 'Class not found'}), 404

    roster = list_credentials_by_class(class_id)
    disabled = 0
    failed = []
    for student in roster:
        email = student['email']
        try:
            _disable_cognito_user(email)
            set_disabled(email, True)
            disabled += 1
        except Exception as e:
            logger.warning(f"Could not disable student {email} in class {class_id}: {e}")
            failed.append(email)

    try:
        update_class_status(class_id, 'disabled')
    except Exception as e:
        logger.warning(f"Could not update status for class {class_id}: {e}")

    return jsonify({'status': 'success', 'disabled': disabled, 'failed': failed})


@app.route('/api/admin/classes/<class_id>/te-cleanup', methods=['POST'])
@login_required
def api_class_te_cleanup(class_id):
    """Delete every enrolled student's auto-provisioned ThousandEyes
    Account Group + user for this class. Destructive and irreversible -
    the frontend requires a double confirmation before calling this.
    Deliberately separate from the 'disable' action above: disabling login
    is routine end-of-class cleanup, deleting TE resources is a bigger
    decision a proctor may want to defer or skip."""
    user_email = session.get('user_email', '')
    if not _is_proctor(user_email):
        return jsonify({'error': 'Access denied'}), 403

    te_token = _get_te_admin_token()
    if not te_token:
        return jsonify({'error': (
            f'The super admin ({SUPER_ADMIN_EMAIL}) has not saved a ThousandEyes token on their '
            'own Credentials page - that token is required to manage ThousandEyes resources.'
        )}), 400

    cls = get_class(class_id)
    if not cls:
        return jsonify({'error': 'Class not found'}), 404

    roster = list_credentials_by_class(class_id)
    cleaned = 0
    failed = []
    for student in roster:
        email = student['email']
        group_id = student.get('te_account_group_id')
        user_id = student.get('te_user_id')
        if not group_id and not user_id:
            continue
        try:
            thousandeyes_admin.deprovision_student(te_token, group_id, user_id)
            clear_te_provisioning(email)
            cleaned += 1
        except thousandeyes_admin.WrongOrganizationError as e:
            # Fail the whole batch loudly - this means the stored token no
            # longer belongs to the required org, so continuing would risk
            # silently skipping every student. Better to stop immediately.
            logger.error(f"TE cleanup aborted for class {class_id}: {e}")
            return jsonify({'error': str(e)}), 400
        except thousandeyes_admin.ThousandEyesAdminError as e:
            logger.warning(f"Could not clean up TE resources for {email}: {e}")
            failed.append(email)

    return jsonify({'status': 'success', 'cleaned': cleaned, 'failed': failed})


# ============================================================================
# Public self-registration (no auth) - QR join flow
# ============================================================================
#
# This is the only unauthenticated route in the app that creates real
# resources (a Cognito login and, if configured, a ThousandEyes account),
# so it gets its own light anti-abuse layer: a honeypot field plus a small
# in-memory per-IP rate limit. Good enough for a classroom-scale audience
# scanning a QR code off a screen/handout, not meant to withstand a
# determined attacker - there's nothing sensitive to steal (no admin
# capability is reachable from here), the worst case is spam signups.
# ============================================================================

_join_attempts: Dict[str, list] = {}
# Sized for a full workshop cohort (up to ~40 students) joining from the
# SAME public IP - e.g. everyone on one venue Wi-Fi/NAT scanning the QR
# code within a few minutes of each other, plus some slack for page
# refreshes/retries. This is only a per-IP counter, not per-email, so a
# shared classroom IP burns through it fast; 100 gives real headroom
# without meaningfully weakening the anti-bot intent (a bot spamming from
# one IP still gets capped well below anything useful).
_JOIN_RATE_LIMIT = 100         # max attempts
_JOIN_RATE_WINDOW_SECS = 3600  # per hour, per IP


def _join_rate_limited(ip: str) -> bool:
    now = time.time()
    attempts = [t for t in _join_attempts.get(ip, []) if now - t < _JOIN_RATE_WINDOW_SECS]
    attempts.append(now)
    _join_attempts[ip] = attempts
    return len(attempts) > _JOIN_RATE_LIMIT


_survey_submit_attempts: Dict[str, list] = {}
_SURVEY_SUBMIT_RATE_LIMIT = 80
_SURVEY_SUBMIT_WINDOW_SECS = 3600


def _survey_submit_rate_limited(ip: str) -> bool:
    now = time.time()
    attempts = [
        t for t in _survey_submit_attempts.get(ip, [])
        if now - t < _SURVEY_SUBMIT_WINDOW_SECS
    ]
    attempts.append(now)
    _survey_submit_attempts[ip] = attempts
    return len(attempts) > _SURVEY_SUBMIT_RATE_LIMIT


@app.route('/api/survey/locations', methods=['GET'])
def api_survey_locations():
    """
    Public, read-only, unauthenticated: live class locations, as typed on
    the class form. Question 1 of the pre/post survey uses this list as-is.

    Only the `location` field is read from Classes - nothing else (no
    join_token, no internal ids) is exposed.
    """
    try:
        classes = list_classes()
        locations = sorted({
            (c.get('location') or '').strip()
            for c in classes
            if (c.get('location') or '').strip()
        })
        return jsonify({
            'status': 'success',
            'locations': locations,
        })
    except Exception as e:
        logger.error(f"Error listing survey locations: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/survey/submit', methods=['POST'])
def api_survey_submit():
    """Anonymous survey ingest. Writes the class location as-is to SharePoint.

    The old Power Automate HTTP triggers reject event names that are not in
    a closed enum. SharePoint field_3 is plain text, so the lab writes the
    item directly.
    """
    ip = request.headers.get('X-Forwarded-For', request.remote_addr or '').split(',')[0].strip()
    if ip and _survey_submit_rate_limited(ip):
        return jsonify({'error': 'Too many submissions from this network. Try again shortly.'}), 429
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({'error': 'Expected a JSON survey payload'}), 400
    survey_id = (payload.get('survey') or '').strip()
    if survey_id not in ('pre-event', 'post-event'):
        return jsonify({'error': 'Unknown survey'}), 400
    answers = payload.get('answers') or {}
    if not isinstance(answers, dict) or not (answers.get('event') or '').strip():
        return jsonify({'error': 'Event location is required'}), 400
    if not sharepoint_survey.survey_write_configured():
        logger.error("Survey submit rejected: SharePoint Graph credentials are not configured")
        return jsonify({'error': 'Survey storage is not configured'}), 503
    try:
        result = sharepoint_survey.create_survey_item(payload)
        return jsonify({'status': 'success', 'event': result.get('event')})
    except Exception:
        logger.exception("Survey submit failed")
        return jsonify({'error': 'Could not store the survey response'}), 502


@app.route('/join/<join_token>', methods=['GET'])
def join_class(join_token):
    """Public self-registration page for one scheduled class."""
    cls = get_class_by_join_token(join_token)
    if not cls or cls.get('status') == 'disabled':
        return render_template('join.html', valid=False), 404
    return render_template('join.html', valid=True, join_token=join_token, cls=cls)


@app.route('/api/join/<join_token>', methods=['POST'])
def api_join_class(join_token):
    """Public registration handler: creates the student's Cognito login,
    tags them to this class, and (if an org-admin TE token is configured)
    provisions a dedicated ThousandEyes Account Group + user for them.

    TE provisioning failures are logged but never block the Cognito account
    from being created - a partial success (login works, TE doesn't) is
    far better than blocking the whole signup on a third-party API hiccup;
    a proctor can retry TE provisioning for that student manually later.
    """
    client_ip = request.headers.get('X-Forwarded-For', request.remote_addr or 'unknown').split(',')[0].strip()
    if _join_rate_limited(client_ip):
        return jsonify({'error': 'Too many signup attempts from this network. Please try again later.'}), 429

    data = request.json or {}
    # Honeypot: a hidden field real browsers never fill in. Any non-empty
    # value here means a bot filled every field blindly - silently succeed
    # without doing anything, so the bot can't tell it was detected.
    if (data.get('website') or '').strip():
        return jsonify({'status': 'success'})

    full_name = (data.get('name') or '').strip()
    company = (data.get('company') or '').strip()
    email = (data.get('email') or '').strip().lower()

    if not full_name or not email or '@' not in email:
        return jsonify({'error': 'Name and a valid email address are required'}), 400

    cls = get_class_by_join_token(join_token)
    if not cls or cls.get('status') == 'disabled':
        return jsonify({'error': 'This class link is no longer active'}), 404

    name_parts = full_name.split(None, 1)
    first_name = name_parts[0] if name_parts else ''
    last_name = name_parts[1] if len(name_parts) > 1 else ''

    try:
        _create_cognito_student(email, first_name, last_name)
    except cognito_client.exceptions.UsernameExistsException:
        pass  # Already registered (e.g. re-scanning after a page refresh) - fine, just (re)tag below.
    except Exception as e:
        logger.error(f"Error creating student {email} via class join {cls['class_id']}: {str(e)}")
        return jsonify({'error': 'Could not create your account. Please tell your proctor.'}), 500

    te_status = 'skipped'
    track = class_track(cls)
    workshop_join = is_workshop(track) and _workshops_enabled()
    try:
        if workshop_join:
            existing = get_user_credentials(email)
            if existing.get("class_id") == cls["class_id"] and existing.get("pod"):
                pod = int(existing["pod"])
            else:
                pod = allocate_pod(cls["class_id"])
                from agenticops.world import Pod
                Pod.reset(pod)
            save_user_credentials(
                email, company=company or None, class_id=cls["class_id"], pod=pod
            )
            te_status = "skipped_workshop"
        else:
            save_user_credentials(email, company=company or None, class_id=cls["class_id"])
    except Exception as e:
        logger.warning(f"Could not save roster metadata for {email}: {e}")

    if is_workshop(track) and not workshop_join:
        te_status = "skipped_workshop_disabled"
    elif not workshop_join:
        te_admin_token = _get_te_admin_token()
        if te_admin_token:
            try:
                result = thousandeyes_admin.provision_student(te_admin_token, full_name, email)
                save_user_credentials(
                    email,
                    te_account_group_id=result['account_group_id'],
                    te_user_id=result['user_id']
                )
                te_status = 'provisioned'
            except thousandeyes_admin.WrongOrganizationError as e:
                # Never provision into the wrong org - refuse and move on. The
                # student's Cognito account was already created above, so this
                # is a partial success (login works, TE doesn't), not a hard
                # failure of the whole signup.
                logger.error(f"TE auto-provisioning refused for {email}: {e}")
                te_status = 'wrong_org'
            except thousandeyes_admin.ThousandEyesAdminError as e:
                logger.warning(f"TE auto-provisioning failed for {email}: {e}")
                te_status = 'failed'

    logger.info(f"Self-registered {email} into class {cls['class_id']} (TE: {te_status}, track: {track})")
    return jsonify({'status': 'success', 'email': email, 'te_provisioning': te_status})


# ============================================================================
# Settings/Administration Routes
# ============================================================================

@app.route('/admin/guide')
@login_required
def admin_guide():
    """Proctor-only run-of-show guide: architecture, workflow diagram,
    pre-workshop setup, day-of checklist, and troubleshooting. Purely
    informational - no state-changing actions live on this page."""
    user_email = session.get('user_email', '')
    if not _is_proctor(user_email):
        return jsonify({'error': 'Access denied - proctor access required'}), 403
    return render_template(
        'proctor_guide.html', email=user_email,
        super_admin_email=SUPER_ADMIN_EMAIL,
        required_org_name=thousandeyes_admin.REQUIRED_ORG_NAME,
        proctor_emails=', '.join(_get_proctor_emails())
    )


@app.route('/admin/settings')
@login_required
def admin_settings():
    """Settings and administration page for proctors."""
    user_email = session.get('user_email', '')
    if not _is_proctor(user_email):
        return jsonify({'error': 'Access denied - proctor access required'}), 403
    
    return render_template(
        'admin_settings.html', email=user_email,
        splunk_ao_url=splunk_ao_telemetry.get_console_url(),
        splunk_ao_dashboard_url=splunk_ao_telemetry.get_dashboard_url()
    )


@app.route('/api/admin/settings/config', methods=['GET'])
@login_required
def get_settings():
    """Get current configuration (sensitive values redacted)."""
    user_email = session.get('user_email', '')
    if not _is_proctor(user_email):
        return jsonify({'error': 'Access denied'}), 403
    
    return jsonify({
        'cognito_domain': os.getenv('COGNITO_DOMAIN', ''),
        'cognito_client_id': os.getenv('COGNITO_CLIENT_ID', ''),
        'cognito_region': os.getenv('COGNITO_REGION', 'us-east-1'),
        'app_url': os.getenv('APP_URL', ''),
        'bedrock_region': os.getenv('BEDROCK_REGION', 'us-east-1'),
        'dynamodb_region': os.getenv('DYNAMODB_REGION', 'us-east-1'),
        'dynamodb_table': os.getenv('DYNAMODB_TABLE', ''),
        'proctor_emails': os.getenv('PROCTOR_EMAILS', ''),
        'encryption_key_set': bool(os.getenv('ENCRYPTION_KEY')),
        'flask_env': os.getenv('FLASK_ENV', 'development'),
        'has_cognito_secret': bool(os.getenv('COGNITO_CLIENT_SECRET'))
    })


@app.route('/api/admin/settings/update', methods=['POST'])
@login_required
def update_settings():
    """Update configuration settings."""
    user_email = session.get('user_email', '')
    if not _is_proctor(user_email):
        return jsonify({'error': 'Access denied'}), 403
    
    data = request.json
    
    try:
        env_content = _read_dotenv()

        if 'cognito_domain' in data:
            env_content['COGNITO_DOMAIN'] = data['cognito_domain']
        if 'cognito_client_id' in data:
            env_content['COGNITO_CLIENT_ID'] = data['cognito_client_id']
        if 'proctor_emails' in data:
            env_content['PROCTOR_EMAILS'] = data['proctor_emails']

        secret_updates = {}
        if data.get('cognito_client_secret'):
            secret_updates['COGNITO_CLIENT_SECRET'] = data['cognito_client_secret']
        if data.get('encryption_key'):
            secret_updates['ENCRYPTION_KEY'] = data['encryption_key']
        if secret_updates:
            if os.getenv('APP_SECRETS_NAME'):
                upsert_app_secrets(secret_updates)
            else:
                env_content.update(secret_updates)
                os.environ.update(secret_updates)

        _write_dotenv(env_content)

        logger.info(f"Settings updated by {user_email}")
        
        return jsonify({
            'status': 'success',
            'message': 'Settings saved. Flask will need to restart for changes to take effect.'
        })
    
    except Exception as e:
        logger.error(f"Error updating settings: {str(e)}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/admin/workshop/smoke', methods=['POST'])
@login_required
def workshop_smoke():
    """Pre-class check: Standard change approve+close, both resolution codes, model ids.

    Writes real ServiceNow rows under correlation id workshop-smoke.
    """
    user_email = session.get('user_email', '')
    if not _is_proctor(user_email):
        return jsonify({'error': 'Access denied'}), 403
    from agenticops.servicenow import run_workshop_smoke
    try:
        result = run_workshop_smoke()
    except Exception:
        logger.exception("workshop smoke failed")
        return jsonify({'ok': False, 'error': 'Workshop smoke check failed'}), 500
    hybrid_off = CLAUDE_MODEL_ID_ANSWER == CLAUDE_MODEL_ID
    result['models'] = {
        'chat': CLAUDE_MODEL_ID,
        'html': CLAUDE_MODEL_ID_HTML,
        'answer': CLAUDE_MODEL_ID_ANSWER,
        'hybrid_off': hybrid_off,
    }
    if not hybrid_off:
        result['ok'] = False
        result.setdefault('checks', []).append({
            'name': 'model',
            'ok': False,
            'detail': (
                f"Answer model {CLAUDE_MODEL_ID_ANSWER} differs from chat model "
                f"{CLAUDE_MODEL_ID}. The Sonnet rewrite is on."
            ),
        })
    else:
        result.setdefault('checks', []).append({
            'name': 'model',
            'ok': True,
            'detail': (
                f"chat {CLAUDE_MODEL_ID}; html {CLAUDE_MODEL_ID_HTML}; "
                f"answer {CLAUDE_MODEL_ID_ANSWER}"
            ),
        })
    logger.info("Workshop smoke by %s ok=%s", user_email, result.get('ok'))
    return jsonify(result)


@app.route('/api/admin/system/status', methods=['GET'])
@login_required
def system_status():
    """Get system status."""
    user_email = session.get('user_email', '')
    if not _is_proctor(user_email):
        return jsonify({'error': 'Access denied'}), 403
    
    import psutil
    import subprocess
    
    try:
        # Get CPU and memory
        cpu_percent = psutil.cpu_percent(interval=1)
        memory = psutil.virtual_memory()
        
        # Get Flask service status
        result = subprocess.run(
            ['/usr/bin/systemctl', 'is-active', 'flask-app'],
            capture_output=True,
            text=True,
            timeout=5
        )
        flask_status = result.stdout.strip()
        
        # Get last restart time
        result = subprocess.run(
            ['/usr/bin/systemctl', 'show', 'flask-app', '-p', 'StateChangeTimestamp'],
            capture_output=True,
            text=True,
            timeout=5
        )
        restart_time = result.stdout.strip()
        
        return jsonify({
            'cpu_percent': cpu_percent,
            'memory_percent': memory.percent,
            'memory_used_mb': memory.used // (1024 ** 2),
            'memory_total_mb': memory.total // (1024 ** 2),
            'flask_status': flask_status,
            'restart_time': restart_time
        })
    
    except Exception as e:
        logger.warning(f"Could not get system status: {str(e)}")
        return jsonify({
            'error': 'Could not retrieve system status',
            'details': str(e)
        }), 500


@app.route('/api/admin/system/restart', methods=['POST'])
@login_required
def restart_flask():
    """Restart Flask application."""
    user_email = session.get('user_email', '')
    if not _is_proctor(user_email):
        return jsonify({'error': 'Access denied'}), 403
    
    try:
        import subprocess
        
        logger.info(f"Flask restart requested by {user_email}")
        
        subprocess.run(
            ['/usr/bin/sudo', '/usr/bin/systemctl', 'restart', 'flask-app'],
            timeout=10
        )
        
        return jsonify({
            'status': 'success',
            'message': 'Flask is restarting. Page will reload in 5 seconds.'
        })
    
    except Exception as e:
        logger.error(f"Error restarting Flask: {str(e)}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/admin/system/logs', methods=['GET'])
@login_required
def get_logs():
    """Get recent Flask logs, with optional filters:
      - user: case-insensitive substring match on email (or any text)
      - q: case-insensitive substring match on free text
      - level: ERROR | WARNING | INFO - matches the level Flask's logger
        writes into each line (e.g. "app - ERROR - ...")
      - since: minutes; only journal lines from the last N minutes

    All filters are ANDed together. Filtering pulls a much bigger tail
    window since matches could otherwise easily fall outside the default
    last-100-lines view.
    """
    user_email = session.get('user_email', '')
    if not _is_proctor(user_email):
        return jsonify({'error': 'Access denied'}), 403

    user_filter = (request.args.get('user') or '').strip()
    text_filter = (request.args.get('q') or '').strip()
    level_filter = (request.args.get('level') or '').strip().upper()
    since_minutes = (request.args.get('since') or '').strip()

    any_filter = bool(user_filter or text_filter or level_filter or since_minutes)
    tail_lines = '5000' if any_filter else '100'

    try:
        import subprocess

        cmd = ['/usr/bin/sudo', '/usr/bin/journalctl', '-u', 'flask-app', '--no-pager']
        if since_minutes.isdigit():
            cmd += ['--since', f'{since_minutes} minutes ago']
        else:
            cmd += ['-n', tail_lines]

        result = subprocess.run(cmd, capture_output=True, text=True, timeout=5)

        # journalctl's output always ends with a trailing newline, which
        # would become a leading blank line once we reverse the order below.
        logs = result.stdout.split('\n')
        while logs and logs[-1] == '':
            logs.pop()

        if user_filter:
            needle = user_filter.lower()
            logs = [line for line in logs if needle in line.lower()]
        if text_filter:
            needle = text_filter.lower()
            logs = [line for line in logs if needle in line.lower()]
        if level_filter in ('ERROR', 'WARNING', 'INFO'):
            # Flask's default formatter writes "LEVEL" as its own token
            # (e.g. "... - ERROR - ..."), so match on word boundaries to
            # avoid "ERROR" also matching inside unrelated words.
            import re
            pattern = re.compile(r'\b' + re.escape(level_filter) + r'\b')
            logs = [line for line in logs if pattern.search(line)]

        if any_filter:
            # Keep the response light even if filters match a lot.
            logs = logs[-300:]

        # journalctl returns oldest-first; flip so the newest entry is
        # always at the top of the list (and therefore the top of the page).
        logs = list(reversed(logs))

        return jsonify({
            'status': 'success',
            'logs': logs,
            'filters': {
                'user': user_filter or None,
                'q': text_filter or None,
                'level': level_filter or None,
                'since_minutes': since_minutes or None
            }
        })
    
    except Exception as e:
        logger.warning(f"Could not retrieve logs: {str(e)}")
        return jsonify({
            'logs': ['Could not retrieve logs. Make sure you have sudo access.']
        })


@app.route('/api/admin/deploy/git-pull', methods=['POST'])
@login_required
def git_pull():
    """Pull latest code from git."""
    user_email = session.get('user_email', '')
    if not _is_proctor(user_email):
        return jsonify({'error': 'Access denied'}), 403
    
    try:
        import subprocess
        
        logger.info(f"Git pull requested by {user_email}")
        
        result = subprocess.run(
            ['/usr/bin/git', 'pull', 'origin', 'main'],
            capture_output=True,
            text=True,
            timeout=30,
            cwd='/home/ubuntu/ai-assurance-lab'
        )
        
        # Restart Flask
        subprocess.run(
            ['/usr/bin/sudo', '/usr/bin/systemctl', 'restart', 'flask-app'],
            timeout=10
        )
        
        return jsonify({
            'status': 'success',
            'message': 'Code updated and Flask restarted',
            'output': result.stdout
        })
    
    except Exception as e:
        logger.error(f"Error pulling code: {str(e)}")
        return jsonify({'error': str(e)}), 500

# ============================================================================
# Static Pages
# ============================================================================

@app.route('/')
def index():
    """Home page - redirect to login if not authenticated."""
    if 'user_email' in session:
        return redirect(url_for('lab'))
    return redirect(url_for('login'))


# ============================================================================
# Error Handlers
# ============================================================================

@app.errorhandler(404)
def not_found(e):
    """Handle 404 errors."""
    logger.warning(f"404 error: {request.path}")
    return jsonify({'error': 'Not found'}), 404


@app.errorhandler(500)
def server_error(e):
    """Handle 500 errors."""
    logger.error(f"500 error: {str(e)}")
    return jsonify({'error': 'Internal server error'}), 500


if __name__ == '__main__':
    # Check for required environment variables
    required_vars = [
        'COGNITO_DOMAIN',
        'COGNITO_CLIENT_ID',
        'COGNITO_CLIENT_SECRET',
        'ENCRYPTION_KEY'
    ]
    
    missing = [var for var in required_vars if not os.getenv(var)]
    if missing:
        logger.error(f"Missing required environment variables: {', '.join(missing)}")
        logger.error("Please set these in .env file")
    
    logger.info(f"Starting Flask app on {APP_URL}")
    app.run(debug=os.getenv('FLASK_ENV') == 'development', host='0.0.0.0', port=5000)
