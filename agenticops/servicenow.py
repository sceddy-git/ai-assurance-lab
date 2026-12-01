"""Live ServiceNow ITSM Table API for the workshop.

Credentials come from the process environment (Secrets Manager overlay).
This module never logs passwords, Authorization headers, or request bodies.
Pod scope is the correlation_id the gateway stamps as `pod` (podN).
"""

from __future__ import annotations

import logging
import os
from typing import Any, Optional
from urllib.parse import quote

import requests

logger = logging.getLogger(__name__)

_TIMEOUT = 20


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


def _assignment_group() -> str:
    return (os.getenv("SERVICENOW_ASSIGNMENT_GROUP") or "AgenticOps Lab").strip()


def _not_configured() -> dict[str, Any]:
    return {
        "error": "ServiceNow is not configured on this lab.",
        "configured": False,
    }


def _request(
    method: str,
    table: str,
    *,
    sys_id: str = "",
    params: Optional[dict[str, str]] = None,
    body: Optional[dict[str, str]] = None,
) -> dict[str, Any]:
    if not configured():
        return _not_configured()
    path = f"/api/now/table/{table}"
    if sys_id:
        path += "/" + quote(sys_id, safe="")
    url = _base_url() + path
    query = {"sysparm_display_value": "true", **(params or {})}
    try:
        response = requests.request(
            method,
            url,
            params=query,
            json=body,
            auth=(_user(), _password()),
            timeout=_TIMEOUT,
            headers={"Accept": "application/json", "Content-Type": "application/json"},
        )
    except requests.RequestException:
        logger.exception("ServiceNow %s %s failed", method, table)
        return {"error": "ServiceNow request failed", "configured": True}

    logger.info("ServiceNow %s %s status=%s", method, table, response.status_code)
    if response.status_code == 401:
        return {
            "error": "ServiceNow rejected the API login (HTTP 401). The API user needs itil, snc_platform_rest_api_access, and snc_basic_auth_api_access, with MFA off.",
            "configured": True,
            "status": 401,
        }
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
        "assignment_group": _val("assignment_group"),
        "correlation_id": _val("correlation_id"),
        "sys_created_on": _val("sys_created_on"),
    }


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
    query = f"correlation_id={pod}"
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
    """NetOps (tier 2). Normal change, still scoped to this pod."""
    body = {
        "short_description": (short_description or "")[:160],
        "description": description or "",
        "assignment_group": _assignment_group(),
        "correlation_id": pod,
        "type": "normal",
    }
    out = _request(
        "POST",
        "change_request",
        params={"sysparm_input_display_value": "true"},
        body=body,
    )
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
    query = f"correlation_id={pod}"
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


def snow_set_change_approval(pod: str, number: str, approval: str) -> dict[str, Any]:
    """NetOps (tier 2). approval is requested, approved, or rejected."""
    wanted = (approval or "").strip().lower()
    if wanted not in ("requested", "approved", "rejected"):
        return {"error": "approval must be requested, approved, or rejected"}
    found = snow_get_change(pod, number=number)
    if found.get("error"):
        return found
    rows = found.get("changes") or []
    if found.get("change"):
        rows = [found["change"]]
    if not rows or not rows[0].get("sys_id"):
        return {"error": f"no change {number} in {pod}", "configured": True}
    sys_id = rows[0]["sys_id"]
    out = _request(
        "PATCH",
        "change_request",
        sys_id=sys_id,
        params={"sysparm_input_display_value": "true"},
        body={"approval": wanted},
    )
    if out.get("error"):
        return out
    return {"ok": True, "change": _record(out.get("result") or {}), "configured": True}
