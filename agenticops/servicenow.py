"""Live ServiceNow ITSM Table API for the workshop.

Credentials come from the process environment (Secrets Manager overlay).
This module never logs passwords, Authorization headers, or request bodies.
Pod scope is the correlation_id the gateway stamps as `pod` (podN).
"""

from __future__ import annotations

import logging
import os
import time
from typing import Any, Optional
from urllib.parse import quote

import requests

logger = logging.getLogger(__name__)

_TIMEOUT = 20
_token_cache: dict[str, Any] = {"access_token": "", "expires_at": 0.0}


def configured() -> bool:
    return bool(_base_url() and _user() and _password())


def _base_url() -> str:
    raw = (os.getenv("SERVICENOW_INSTANCE") or "").strip().rstrip("/")
    if not raw:
        return ""
    if raw.startswith("http://"):
        raw = "https://" + raw[len("http://"):]
    if not raw.startswith("https://"):
        raw = "https://" + raw
    return raw


def _user() -> str:
    return (os.getenv("SERVICENOW_USER") or "").strip()


def _password() -> str:
    return os.getenv("SERVICENOW_PASSWORD") or ""


def public_base_url() -> str:
    """Instance URL for student links. Never includes credentials."""
    return _base_url()


def record_url(table: str, number: str) -> str:
    if not public_base_url() or not number:
        return ""
    return f"{public_base_url()}/{table}.do?sysparm_query=number={quote(number, safe='')}"


def _assignment_group() -> str:
    return (os.getenv("SERVICENOW_ASSIGNMENT_GROUP") or "AgenticOps Lab").strip()


def _client_id() -> str:
    return (os.getenv("SERVICENOW_CLIENT_ID") or "").strip()


def _client_secret() -> str:
    return os.getenv("SERVICENOW_CLIENT_SECRET") or ""


def _oauth_configured() -> bool:
    return bool(_client_id() and _client_secret())


def _not_configured() -> dict[str, Any]:
    return {
        "error": "ServiceNow is not configured on this lab.",
        "configured": False,
    }


def _token_post(data: dict[str, str]) -> tuple[int, dict[str, Any]]:
    try:
        response = requests.post(
            _base_url() + "/oauth_token.do",
            data=data,
            headers={"Accept": "application/json"},
            timeout=_TIMEOUT,
        )
    except requests.RequestException:
        logger.exception("ServiceNow OAuth token request failed")
        return 0, {}
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    logger.info(
        "ServiceNow OAuth grant=%s status=%s has_token=%s",
        data.get("grant_type"),
        response.status_code,
        bool(payload.get("access_token")),
    )
    return response.status_code, payload if isinstance(payload, dict) else {}


def _fetch_access_token(force: bool = False) -> dict[str, Any]:
    """Client-credentials first, then password grant. Never logs tokens or secrets."""
    now = time.time()
    cached = _token_cache.get("access_token") or ""
    if not force and cached and now < float(_token_cache.get("expires_at") or 0):
        return {"ok": True, "access_token": cached}

    attempts = [
        {
            "grant_type": "client_credentials",
            "client_id": _client_id(),
            "client_secret": _client_secret(),
        },
        {
            "grant_type": "password",
            "client_id": _client_id(),
            "client_secret": _client_secret(),
            "username": _user(),
            "password": _password(),
            "scope": "useraccount",
        },
    ]
    last_status = 0
    last_detail = ""
    for data in attempts:
        status, payload = _token_post(data)
        last_status = status
        last_detail = str(payload.get("error_description") or payload.get("error") or "")[:200]
        token = payload.get("access_token")
        if token:
            expires_in = int(payload.get("expires_in") or 1800)
            _token_cache["access_token"] = token
            _token_cache["expires_at"] = now + max(expires_in - 60, 30)
            return {"ok": True, "access_token": token}

    return {
        "error": (
            "ServiceNow OAuth token request failed. For this PDI use a "
            "Client credentials inbound integration with OAuth Application User "
            "set, and glide.oauth.inbound.client.credential.grant_type.enabled=true."
        ),
        "detail": last_detail,
        "configured": True,
        "status": last_status,
    }


def _request(
    method: str,
    table: str,
    *,
    sys_id: str = "",
    params: Optional[dict[str, str]] = None,
    body: Optional[dict[str, str]] = None,
    _retried: bool = False,
) -> dict[str, Any]:
    if not configured():
        return _not_configured()
    path = f"/api/now/table/{table}"
    if sys_id:
        path += "/" + quote(sys_id, safe="")
    url = _base_url() + path
    query = {"sysparm_display_value": "true", **(params or {})}
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    auth = None
    if _oauth_configured():
        token = _fetch_access_token(force=_retried)
        if token.get("error"):
            return token
        headers["Authorization"] = "Bearer " + token["access_token"]
    else:
        auth = (_user(), _password())
    try:
        response = requests.request(
            method,
            url,
            params=query,
            json=body,
            auth=auth,
            timeout=_TIMEOUT,
            headers=headers,
        )
    except requests.RequestException:
        logger.exception("ServiceNow %s %s failed", method, table)
        return {"error": "ServiceNow request failed", "configured": True}

    logger.info("ServiceNow %s %s status=%s", method, table, response.status_code)
    if response.status_code == 401 and _oauth_configured() and not _retried:
        return _request(method, table, sys_id=sys_id, params=params, body=body, _retried=True)
    if response.status_code == 401:
        if _oauth_configured():
            msg = "ServiceNow rejected the OAuth bearer token (HTTP 401)."
        else:
            msg = (
                "ServiceNow rejected Basic auth (HTTP 401). This PDI is blocking "
                "Basic auth even with the API roles. Create an OAuth client "
                "(System OAuth → Application Registry) and put CLIENT_ID and "
                "CLIENT_SECRET in Secrets Manager."
            )
        return {"error": msg, "configured": True, "status": 401}
    if response.status_code >= 400:
        detail = ""
        try:
            payload = response.json()
            detail = str(payload.get("error", payload))[:300]
        except ValueError:
            detail = (response.text or "")[:300]
        return {
            "error": f"ServiceNow {method} {table} returned HTTP {response.status_code}",
            "detail": detail,
            "configured": True,
            "status": response.status_code,
        }
    try:
        payload = response.json()
    except ValueError:
        return {"error": "ServiceNow returned a non-JSON body", "configured": True}
    result = payload.get("result", payload)
    return {"configured": True, "result": result}


def _record(row: dict[str, Any]) -> dict[str, Any]:
    def _val(key: str) -> str:
        value = row.get(key)
        if isinstance(value, dict):
            return str(value.get("display_value") or value.get("value") or "")
        return "" if value is None else str(value)

    return {
        "number": _val("number"),
        "sys_id": _val("sys_id"),
        "short_description": _val("short_description"),
        "state": _val("state"),
        "approval": _val("approval"),
        "close_code": _val("close_code"),
        "type": _val("type"),
        "assignment_group": _val("assignment_group"),
        "correlation_id": _val("correlation_id"),
        "sys_created_on": _val("sys_created_on"),
        "url": record_url(
            "change_request" if _val("number").upper().startswith("CHG") else "incident",
            _val("number"),
        ),
    }


def _approval_kind(raw: str) -> str:
    text = " ".join((raw or "").strip().lower().replace("_", " ").split())
    if text in ("not requested", "not yet requested"):
        return "not_requested"
    if text in ("requested", "approved", "rejected"):
        return text
    return text


_model_cache: dict[str, str] = {}


def _chg_model_sys_id(name: str) -> str:
    key = (name or "").strip().lower()
    if not key:
        return ""
    cached = _model_cache.get(key)
    if cached:
        return cached
    out = _request(
        "GET",
        "chg_model",
        params={
            "sysparm_query": f"name={name}^active=true",
            "sysparm_limit": "1",
            "sysparm_fields": "sys_id,name",
        },
    )
    rows = out.get("result") or []
    if not isinstance(rows, list):
        rows = [rows]
    if not rows:
        return ""
    sid = rows[0].get("sys_id")
    if isinstance(sid, dict):
        sid = sid.get("value") or sid.get("display_value")
    sid = str(sid or "").strip()
    if sid:
        _model_cache[key] = sid
    return sid


def _approver_rows(change_sys_id: str) -> list[dict[str, str]]:
    out = _request(
        "GET",
        "sysapproval_approver",
        params={
            "sysparm_query": f"document_id={change_sys_id}",
            "sysparm_limit": "50",
            "sysparm_display_value": "all",
        },
    )
    rows = out.get("result") or []
    if not isinstance(rows, list):
        rows = [rows]
    parsed: list[dict[str, str]] = []
    for row in rows:
        def _cell(key: str) -> str:
            value = row.get(key)
            if isinstance(value, dict):
                return str(value.get("value") or value.get("display_value") or "")
            return "" if value is None else str(value)

        parsed.append({
            "sys_id": _cell("sys_id"),
            "state": _cell("state"),
            "approver": (
                str((row.get("approver") or {}).get("display_value") or "")
                if isinstance(row.get("approver"), dict)
                else _cell("approver")
            ),
        })
    return [row for row in parsed if row.get("sys_id")]


def _set_open_approvers(change_sys_id: str, state: str) -> int:
    """Approve/reject records this integration user is allowed to write.

    CAB-member rows return HTTP 200 and stay Requested — count only writes
    that actually stick.
    """
    wanted = (state or "").strip().lower()
    updated = 0
    for row in _approver_rows(change_sys_id):
        if _approval_kind(row.get("state") or "") == wanted:
            continue
        out = _request(
            "PATCH",
            "sysapproval_approver",
            sys_id=row["sys_id"],
            body={"state": wanted},
        )
        rec = out.get("result") or {}
        new_state = rec.get("state")
        if isinstance(new_state, dict):
            new_state = new_state.get("display_value") or new_state.get("value")
        if _approval_kind(str(new_state or "")) == wanted:
            updated += 1
    return updated


def _first_record(found: dict[str, Any], key: str) -> Optional[dict[str, Any]]:
    if found.get(key[:-1] if key.endswith("s") else key):
        single = found.get("incident") or found.get("change")
        if single:
            return single
    rows = found.get(key) or []
    return rows[0] if rows else None


def snow_create_incident(
    pod: str,
    short_description: str,
    description: str,
    urgency: str = "2",
    impact: str = "2",
) -> dict[str, Any]:
    """Observer (tier 0) may create an incident scoped to this pod."""
    body = {
        "short_description": (short_description or "")[:160],
        "description": description or "",
        "assignment_group": _assignment_group(),
        "correlation_id": pod,
        "urgency": str(urgency or "2"),
        "impact": str(impact or "2"),
        "category": "network",
    }
    out = _request(
        "POST",
        "incident",
        params={"sysparm_input_display_value": "true"},
        body=body,
    )
    if out.get("error"):
        return out
    record = _record(out.get("result") or {})
    return {"ok": True, "incident": record, "configured": True}


def snow_get_incident(pod: str, number: str = "", sys_id: str = "") -> dict[str, Any]:
    if sys_id:
        out = _request("GET", "incident", sys_id=sys_id)
        if out.get("error"):
            return out
        record = _record(out.get("result") or {})
        if record.get("correlation_id") != pod:
            return {"error": f"incident is not in {pod}", "configured": True}
        return {"ok": True, "incident": record, "configured": True}
    query = f"correlation_id={pod}^ORDERBYDESCsys_created_on"
    if number:
        query = f"number={number}^correlation_id={pod}"
    out = _request(
        "GET",
        "incident",
        params={"sysparm_query": query, "sysparm_limit": "10"},
    )
    if out.get("error"):
        return out
    rows = out.get("result") or []
    if not isinstance(rows, list):
        rows = [rows]
    incidents = [_record(row) for row in rows]
    if number and not incidents:
        return {"error": f"no incident {number} in {pod}", "configured": True}
    return {"ok": True, "incidents": incidents, "configured": True}


def snow_create_change(
    pod: str,
    short_description: str,
    description: str,
) -> dict[str, Any]:
    """NetOps (tier 2). Standard change for this known branch remediation.

    Normal/Emergency models on this PDI route through CAB groups the lab
    OAuth user cannot approve. Standard comes back approved so Lab 2.1
    can actually apply the network write after snow_set_change_approval.
    """
    body = {
        "short_description": (short_description or "")[:160],
        "description": description or "",
        "assignment_group": _assignment_group(),
        "correlation_id": pod,
        "type": "standard",
    }
    model_id = _chg_model_sys_id("Standard")
    if model_id:
        body["chg_model"] = model_id
    # Do not send sysparm_input_display_value: "standard" is the backend
    # value, and that flag forced every create onto the Normal model.
    out = _request("POST", "change_request", body=body)
    if out.get("error"):
        return out
    record = _record(out.get("result") or {})
    return {"ok": True, "change": record, "configured": True}


def snow_get_change(pod: str, number: str = "", sys_id: str = "") -> dict[str, Any]:
    if sys_id:
        out = _request("GET", "change_request", sys_id=sys_id)
        if out.get("error"):
            return out
        record = _record(out.get("result") or {})
        if record.get("correlation_id") != pod:
            return {"error": f"change is not in {pod}", "configured": True}
        return {"ok": True, "change": record, "configured": True}
    query = f"correlation_id={pod}^ORDERBYDESCsys_created_on"
    if number:
        query = f"number={number}^correlation_id={pod}"
    out = _request(
        "GET",
        "change_request",
        params={"sysparm_query": query, "sysparm_limit": "10"},
    )
    if out.get("error"):
        return out
    rows = out.get("result") or []
    if not isinstance(rows, list):
        rows = [rows]
    changes = [_record(row) for row in rows]
    if number and not changes:
        return {"error": f"no change {number} in {pod}", "configured": True}
    return {"ok": True, "changes": changes, "configured": True}


def _load_change(pod: str, number: str) -> dict[str, Any]:
    found = snow_get_change(pod, number=number)
    if found.get("error"):
        return found
    rows = found.get("changes") or []
    if found.get("change"):
        rows = [found["change"]]
    if not rows or not rows[0].get("sys_id"):
        return {"error": f"no change {number} in {pod}", "configured": True}
    return {"ok": True, "change": rows[0], "configured": True}


def _advance_change_for_request(sys_id: str) -> None:
    """Move New → Assess (Normal) or New → Authorize (Emergency)."""
    for state in ("-4", "-3"):
        out = _request("PATCH", "change_request", sys_id=sys_id, body={"state": state})
        if not out.get("error"):
            return


def _close_approved_change(sys_id: str) -> None:
    """Walk Standard: New → Scheduled → Implement → Review → Closed.

    Approval=Approved with state=New looks unfinished in the UI. Illegal
    jumps 403 and are skipped. Review → Closed also 403s unless close_code
    and close_notes are set; "successful" is the value this PDI accepts.
    """
    for state in ("-2", "-1", "0"):
        _request("PATCH", "change_request", sys_id=sys_id, body={"state": state})
    _request(
        "PATCH",
        "change_request",
        sys_id=sys_id,
        body={
            "state": "3",
            "close_code": "successful",
            "close_notes": "Approved and implemented for this pod.",
        },
    )


def snow_set_change_approval(pod: str, number: str, approval: str) -> dict[str, Any]:
    """NetOps (tier 2). Drive request/approve via state + approver records.

    PATCHing change_request.approval is ignored by the change model (HTTP 200,
    field unchanged). Request = move to Assess/Authorize. Approve = write
    sysapproval_approver rows this account is allowed to touch.
    """
    wanted = (approval or "").strip().lower()
    if wanted not in ("requested", "approved", "rejected"):
        return {"error": "approval must be requested, approved, or rejected"}
    loaded = _load_change(pod, number)
    if loaded.get("error"):
        return loaded
    record = loaded["change"]
    sys_id = record["sys_id"]
    current = _approval_kind(record.get("approval") or "")
    if wanted == "requested" and current in ("requested", "approved"):
        return {"ok": True, "change": record, "configured": True}
    if wanted == "rejected" and current == "rejected":
        return {"ok": True, "change": record, "configured": True}

    if wanted == "requested":
        _advance_change_for_request(sys_id)
    elif wanted == "approved":
        if current != "approved":
            if current == "not_requested":
                _advance_change_for_request(sys_id)
            _set_open_approvers(sys_id, "approved")
        check = _load_change(pod, number)
        if check.get("error"):
            return check
        if _approval_kind((check.get("change") or {}).get("approval") or "") != "approved":
            record = check["change"]
            return {
                "ok": False,
                "error": (
                    f"{number} approval is still {record.get('approval') or 'unchanged'} "
                    f"(state {record.get('state') or 'unknown'}). This change is waiting "
                    "on CAB members this lab account cannot approve. Create a new "
                    "ServiceNow change for this pod and approve that one, then apply "
                    "the network write."
                ),
                "change": record,
                "configured": True,
            }
        _close_approved_change(sys_id)
    else:
        _set_open_approvers(sys_id, "rejected")
        _request("PATCH", "change_request", sys_id=sys_id, body={"state": "4"})

    refreshed = _load_change(pod, number)
    if refreshed.get("error"):
        return refreshed
    record = refreshed["change"]
    got = _approval_kind(record.get("approval") or "")
    if wanted == "requested" and got in ("requested", "approved"):
        return {"ok": True, "change": record, "configured": True}
    if wanted == "approved" and got == "approved":
        return {"ok": True, "change": record, "configured": True}
    if wanted == "rejected" and got == "rejected":
        return {"ok": True, "change": record, "configured": True}
    return {
        "ok": False,
        "error": (
            f"{number} approval is still {record.get('approval') or 'unchanged'} "
            f"(state {record.get('state') or 'unknown'}). This change is waiting "
            "on CAB members this lab account cannot approve. Create a new "
            "ServiceNow change for this pod and approve that one, then apply "
            "the network write."
        ),
        "change": record,
        "configured": True,
    }


def snow_add_incident_work_note(pod: str, work_note: str, number: str = "") -> dict[str, Any]:
    """NetOps (tier 2). Append a work note on this pod's incident."""
    found = snow_get_incident(pod, number=number)
    if found.get("error"):
        return found
    row = _first_record(found, "incidents")
    if not row or not row.get("sys_id"):
        return {"error": f"no incident in {pod}", "configured": True}
    note = (work_note or "").strip()
    if not note:
        return {"error": "work_note is required"}
    out = _request(
        "PATCH",
        "incident",
        sys_id=row["sys_id"],
        params={"sysparm_input_display_value": "true"},
        body={"work_notes": note},
    )
    if out.get("error"):
        return out
    return {"ok": True, "incident": _record(out.get("result") or {}), "configured": True}


# PDI labels close_code "Resolution code". "Solved (Permanently)" is not a
# choice here, so Table API drops it and data policy 403s.
_DEFAULT_RESOLUTION_CODE = "Resolved \u2013 Permanent Fix Applied"
_HANDOFF_RESOLUTION_CODE = "Not Resolved \u2013 Problem Raised"
_RESOLUTION_CODES = (
    "Duplicate",
    "Known error",
    "Resolved by caller",
    "Resolved by problem",
    "Resolved \u2013 Fixed by Vendor",
    "Resolved \u2013 Fixed Without Action",
    _DEFAULT_RESOLUTION_CODE,
    "Workaround provided",
    "Resolved - No response from caller",
    "Not Resolved \u2013 Not Reproducible",
    _HANDOFF_RESOLUTION_CODE,
)
_HANDOFF_HINTS = (
    "did not recover",
    "did not help",
    "didn't recover",
    "didn't help",
    "did not fix",
    "wrong fix",
    "not the wan",
    "problem raised",
    "not resolved",
    "hand off",
    "handed off",
    "follow-up",
    "follow up",
    "application/db",
    "app owner",
    "rolled back",
    "rollback",
)


SMOKE_POD = "workshop-smoke"


def _smoke_check(checks: list[dict[str, Any]], name: str, passed: bool, detail: str) -> None:
    checks.append({"name": name, "ok": bool(passed), "detail": detail})


def run_workshop_smoke() -> dict[str, Any]:
    """Create a Standard change and two incidents, then read them back.

    Uses correlation id workshop-smoke so the rows never appear on a student
    pod. A check fails when ServiceNow accepts the write and the next read
    does not show the expected approval, state, or resolution code.
    """
    checks: list[dict[str, Any]] = []
    if not configured():
        _smoke_check(checks, "configured", False, "ServiceNow is not configured on this lab.")
        return {"ok": False, "checks": checks}
    _smoke_check(checks, "configured", True, "ServiceNow credentials are set.")

    created = snow_create_change(
        SMOKE_POD,
        "Workshop smoke change",
        "Pre-class check. Safe to ignore.",
    )
    change = created.get("change") or {}
    number = change.get("number") or ""
    if created.get("error") or not number:
        _smoke_check(checks, "create change", False, created.get("error") or "no change number")
        return {"ok": False, "checks": checks}
    _smoke_check(
        checks,
        "create change",
        True,
        f"{number} type {change.get('type') or 'unknown'} approval {change.get('approval') or 'unknown'}",
    )

    approved = snow_set_change_approval(SMOKE_POD, number, "approved")
    if approved.get("error") and not approved.get("ok"):
        _smoke_check(checks, "approve change", False, approved.get("error") or "approval failed")
        return {"ok": False, "checks": checks}
    fresh = snow_get_change(SMOKE_POD, number=number)
    row = (fresh.get("changes") or [None])[0] or {}
    approval_ok = _approval_kind(row.get("approval") or "") == "approved"
    closed_ok = (row.get("state") or "").strip().lower() == "closed"
    _smoke_check(
        checks,
        "approve change",
        approval_ok,
        f"{number} approval {row.get('approval') or 'unchanged'}",
    )
    _smoke_check(
        checks,
        "close change",
        closed_ok,
        f"{number} state {row.get('state') or 'unchanged'}",
    )

    def _resolve(label: str, code: str, notes: str) -> None:
        opened = snow_create_incident(SMOKE_POD, f"Workshop smoke {label}", notes)
        incident = opened.get("incident") or {}
        inc_number = incident.get("number") or ""
        if opened.get("error") or not inc_number:
            _smoke_check(checks, f"create incident ({label})", False, opened.get("error") or "no incident number")
            return
        _smoke_check(checks, f"create incident ({label})", True, inc_number)
        resolved = snow_resolve_incident(
            SMOKE_POD,
            notes,
            number=inc_number,
            close_code=code,
        )
        again = snow_get_incident(SMOKE_POD, number=inc_number)
        got = (again.get("incidents") or [None])[0] or {}
        state_ok = _incident_resolved(got)
        code_ok = (got.get("close_code") or "") == code
        detail = (
            f"{inc_number} state {got.get('state') or 'unknown'}, "
            f"resolution code {got.get('close_code') or 'missing'}"
        )
        if resolved.get("error") and not state_ok:
            detail = resolved.get("error") or detail
        _smoke_check(checks, f"resolve incident ({label})", state_ok and code_ok, detail)

    _resolve(
        "permanent fix",
        _DEFAULT_RESOLUTION_CODE,
        "Smoke: checkout recovered after the change.",
    )
    _resolve(
        "problem raised",
        _HANDOFF_RESOLUTION_CODE,
        "Smoke: the change did not recover checkout. Handed to the app owner.",
    )
    return {"ok": all(item["ok"] for item in checks), "checks": checks}


def _resolution_code(raw: str, notes: str = "") -> str:
    text = (raw or "").strip()
    if text in _RESOLUTION_CODES:
        return text
    folded = text.lower().replace("\u2013", "-").replace("\u2014", "-")
    for code in _RESOLUTION_CODES:
        if folded == code.lower().replace("\u2013", "-"):
            return code
    blob = f"{folded} {(notes or '').lower()}"
    if any(hint in blob for hint in _HANDOFF_HINTS):
        return _HANDOFF_RESOLUTION_CODE
    return _DEFAULT_RESOLUTION_CODE


def _incident_resolved(record: dict[str, Any]) -> bool:
    return (record.get("state") or "").strip().lower() in ("resolved", "closed", "6", "7")


def snow_resolve_incident(
    pod: str,
    close_notes: str,
    number: str = "",
    close_code: str = "",
) -> dict[str, Any]:
    """NetOps (tier 2). Resolve this pod's incident with evidence in close notes."""
    found = snow_get_incident(pod, number=number)
    if found.get("error"):
        return found
    row = _first_record(found, "incidents")
    if not row or not row.get("sys_id"):
        return {"error": f"no incident in {pod}", "configured": True}
    notes = (close_notes or "").strip()
    if not notes:
        return {"error": "close_notes are required"}
    if _incident_resolved(row):
        _request(
            "PATCH",
            "incident",
            sys_id=row["sys_id"],
            params={"sysparm_input_display_value": "true"},
            body={"close_notes": notes, "work_notes": notes},
        )
        refreshed = snow_get_incident(pod, number=row.get("number") or number)
        rec = _first_record(refreshed, "incidents") or row
        return {"ok": True, "incident": rec, "configured": True}
    code = _resolution_code(close_code, notes)
    body = {
        "state": "6",
        "incident_state": "6",
        "close_code": code,
        "close_notes": notes,
        "work_notes": notes,
    }
    out = _request(
        "PATCH",
        "incident",
        sys_id=row["sys_id"],
        params={"sysparm_input_display_value": "true"},
        body=body,
    )
    record = _record(out.get("result") or {}) if not out.get("error") else {}
    if out.get("error") or not _incident_resolved(record):
        out = _request(
            "PATCH",
            "incident",
            sys_id=row["sys_id"],
            params={},
            body=body,
        )
        if out.get("error"):
            return out
        record = _record(out.get("result") or {})
    if not _incident_resolved(record):
        return {
            "ok": False,
            "error": (
                f"ServiceNow did not resolve {row.get('number') or 'the incident'}; "
                f"it is still {record.get('state') or row.get('state') or 'New'}."
            ),
            "incident": record or row,
            "configured": True,
        }
    return {"ok": True, "incident": record, "configured": True}


def list_pod_tickets(pod: str) -> dict[str, Any]:
    """Student sidebar: latest incidents and changes for this pod."""
    if not configured():
        return {"configured": False, "instance": "", "incidents": [], "changes": []}
    incidents = snow_get_incident(pod)
    changes = snow_get_change(pod)
    return {
        "configured": True,
        "instance": public_base_url(),
        "incidents": incidents.get("incidents") or [],
        "changes": changes.get("changes") or [],
        "incident_error": incidents.get("error"),
        "change_error": changes.get("error"),
    }
