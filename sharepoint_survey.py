"""Write AI Day survey responses to SharePoint.

The Power Automate HTTP triggers reject any event name that is not in a
closed enum (Mexico City → HTTP 400). The SharePoint columns themselves are
plain text, so the lab writes the class location as-is.

Auth is Microsoft Graph client credentials from the environment / Secrets
Manager. No secrets are hardcoded here.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Dict, Optional

import requests

logger = logging.getLogger(__name__)

SITE_HOST = "cisco.sharepoint.com"
SITE_PATH = "/sites/ThousandEyesChannelTeamHub"
SITE_URL = f"https://{SITE_HOST}{SITE_PATH}"

PRE_LIST_TITLE = "AI Day pre event survey"
POST_LIST_TITLE = "AI Day Post event survey"
PRE_LIST_ID = "9c09ffba-a0bc-4ffa-847a-4e29577dd4ab"
POST_LIST_ID = "1575cb4e-e733-41f3-9ad0-555e79f97e42"
PRE_ITEM_TYPE = "SP.Data.AI_x0020_Day_x0020_pre_x0020_event_x0020_surveyListItem"
POST_ITEM_TYPE = "SP.Data.AI_x0020_Day_x0020_Post_x0020_event_x0020_surveyListItem"

POST_SESSION_FLAGS = (
    ("AI Principles & Optimisation", "field_8"),
    ("MCP Overview", "field_9"),
    ("Meraki MCP Demo", "field_10"),
    ("Catalyst MCP Demo", "field_11"),
    ("Splunk MCP", "field_12"),
    ("ThousandEyes MCP", "field_13"),
)

_site_id: Optional[str] = None
_token_cache: Dict[str, Any] = {}


def survey_write_configured() -> bool:
    if (os.getenv("SHAREPOINT_COOKIE") or "").strip():
        return True
    return bool(
        (os.getenv("SHAREPOINT_TENANT_ID") or "").strip()
        and (os.getenv("SHAREPOINT_CLIENT_ID") or "").strip()
        and (os.getenv("SHAREPOINT_CLIENT_SECRET") or "").strip()
    )


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, (list, tuple)):
        return ", ".join(str(v) for v in value if v not in (None, ""))
    return str(value)


def map_survey_fields(payload: Dict[str, Any]) -> Dict[str, str]:
    """Map the survey JSON body onto SharePoint internal field names."""
    answers = payload.get("answers") or {}
    if not isinstance(answers, dict):
        answers = {}
    survey_id = (payload.get("survey") or "").strip()
    fields = {
        "Title": _as_text(payload.get("submittedAt")),
        "field_1": _as_text(payload.get("timezoneOffsetMinutes")),
        "field_2": _as_text(payload.get("survey") or payload.get("surveyTitle")),
        "field_3": _as_text(answers.get("event")),
    }
    if survey_id == "post-event":
        selected = answers.get("valuable_sessions") or []
        if not isinstance(selected, list):
            selected = [selected] if selected else []
        selected_set = {str(v) for v in selected}
        fields.update({
            "field_4": _as_text(answers.get("overall")),
            "field_5": _as_text(answers.get("recommend")),
            "field_6": _as_text(answers.get("presenters")),
            "field_7": _as_text(answers.get("presenters_feedback")),
            "field_14": _as_text(selected),
            "field_15": _as_text(answers.get("technical_depth")),
            "field_16": _as_text(answers.get("not_covered")),
            "field_17": _as_text(answers.get("lab_experience")),
            "field_18": _as_text(answers.get("confidence_before")),
            "field_19": _as_text(answers.get("confidence_after")),
            "field_20": _as_text(answers.get("anything_else")),
        })
        for label, column in POST_SESSION_FLAGS:
            fields[column] = "1" if label in selected_set else "0"
        return fields
    fields.update({
        "field_4": _as_text(answers.get("familiarity")),
        "field_5": _as_text(answers.get("personal_project")),
        "field_6": _as_text(answers.get("personal_project_detail")),
        "field_7": _as_text(answers.get("confidence_pre")),
        "field_8": _as_text(answers.get("topics_wanted")),
        "field_9": _as_text(answers.get("adoption_challenges")),
    })
    return fields


def _list_id_for(survey_id: str) -> str:
    if (survey_id or "").strip() == "post-event":
        return POST_LIST_ID
    return PRE_LIST_ID


def _graph_token() -> str:
    cached = _token_cache.get("access_token")
    expires = float(_token_cache.get("expires_at") or 0)
    import time
    if cached and expires > time.time() + 60:
        return cached
    tenant = (os.getenv("SHAREPOINT_TENANT_ID") or "").strip()
    client_id = (os.getenv("SHAREPOINT_CLIENT_ID") or "").strip()
    client_secret = (os.getenv("SHAREPOINT_CLIENT_SECRET") or "").strip()
    if not (tenant and client_id and client_secret):
        raise RuntimeError("SharePoint Graph credentials are not configured")
    resp = requests.post(
        f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token",
        data={
            "client_id": client_id,
            "client_secret": client_secret,
            "grant_type": "client_credentials",
            "scope": "https://graph.microsoft.com/.default",
        },
        timeout=20,
    )
    if resp.status_code >= 400:
        logger.error("SharePoint token request failed: HTTP %s", resp.status_code)
        raise RuntimeError("SharePoint token request failed")
    data = resp.json()
    token = data.get("access_token")
    if not token:
        raise RuntimeError("SharePoint token response had no access_token")
    _token_cache["access_token"] = token
    _token_cache["expires_at"] = time.time() + int(data.get("expires_in") or 3600)
    return token


def _headers() -> Dict[str, str]:
    return {
        "Authorization": f"Bearer {_graph_token()}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }


def _graph_site_id() -> str:
    global _site_id
    if _site_id:
        return _site_id
    url = f"https://graph.microsoft.com/v1.0/sites/{SITE_HOST}:{SITE_PATH}"
    resp = requests.get(url, headers=_headers(), timeout=20)
    if resp.status_code >= 400:
        logger.error("SharePoint site lookup failed: HTTP %s", resp.status_code)
        raise RuntimeError("SharePoint site lookup failed")
    site_id = (resp.json() or {}).get("id")
    if not site_id:
        raise RuntimeError("SharePoint site lookup returned no id")
    _site_id = site_id
    return site_id


def _cookie() -> str:
    return (os.getenv("SHAREPOINT_COOKIE") or "").strip()


def _rest_digest() -> str:
    resp = requests.post(
        f"{SITE_URL}/_api/contextinfo",
        headers={
            "Accept": "application/json;odata=verbose",
            "Cookie": _cookie(),
            "User-Agent": "AIAssuranceLab/1.0",
        },
        timeout=20,
    )
    if resp.status_code >= 400:
        logger.error("SharePoint digest failed: HTTP %s", resp.status_code)
        raise RuntimeError("SharePoint digest failed")
    return resp.json()["d"]["GetContextWebInformation"]["FormDigestValue"]


def _create_via_rest(survey_id: str, fields: Dict[str, str]) -> None:
    title = POST_LIST_TITLE if survey_id == "post-event" else PRE_LIST_TITLE
    item_type = POST_ITEM_TYPE if survey_id == "post-event" else PRE_ITEM_TYPE
    digest = _rest_digest()
    body = {"__metadata": {"type": item_type}}
    body.update(fields)
    resp = requests.post(
        f"{SITE_URL}/_api/web/lists/GetByTitle('{title}')/items",
        headers={
            "Accept": "application/json;odata=verbose",
            "Content-Type": "application/json;odata=verbose",
            "X-RequestDigest": digest,
            "Cookie": _cookie(),
            "User-Agent": "AIAssuranceLab/1.0",
        },
        json=body,
        timeout=30,
    )
    if resp.status_code >= 400:
        logger.error("SharePoint REST create failed: HTTP %s", resp.status_code)
        raise RuntimeError(f"SharePoint REST create failed: HTTP {resp.status_code}")


def _create_via_graph(survey_id: str, fields: Dict[str, str]) -> None:
    list_id = _list_id_for(survey_id)
    url = (
        f"https://graph.microsoft.com/v1.0/sites/{_graph_site_id()}"
        f"/lists/{list_id}/items"
    )
    resp = requests.post(
        url,
        headers=_headers(),
        json={"fields": fields},
        timeout=30,
    )
    if resp.status_code >= 400:
        logger.error("SharePoint Graph create failed: HTTP %s", resp.status_code)
        raise RuntimeError(f"SharePoint Graph create failed: HTTP {resp.status_code}")


def create_survey_item(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Create one list item. Returns {ok, list, event} or raises."""
    survey_id = (payload.get("survey") or "").strip()
    fields = map_survey_fields(payload)
    event = fields.get("field_3") or ""
    list_title = POST_LIST_TITLE if survey_id == "post-event" else PRE_LIST_TITLE
    if (
        (os.getenv("SHAREPOINT_TENANT_ID") or "").strip()
        and (os.getenv("SHAREPOINT_CLIENT_ID") or "").strip()
        and (os.getenv("SHAREPOINT_CLIENT_SECRET") or "").strip()
    ):
        _create_via_graph(survey_id, fields)
        mode = "graph"
    elif _cookie():
        _create_via_rest(survey_id, fields)
        mode = "rest"
    else:
        raise RuntimeError("SharePoint write is not configured")
    logger.info(
        "Wrote survey response via %s list=%s event=%s",
        mode,
        list_title,
        event,
    )
    return {"ok": True, "event": event, "list": list_title, "mode": mode}
