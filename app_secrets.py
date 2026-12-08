"""Load application passwords and API keys from AWS Secrets Manager.

Non-secret config (URLs, table names, feature flags) stays in `.env`.
Password/API-key material is a JSON object in Secrets Manager. Values are
never logged. Local/dev keeps working from `.env` when APP_SECRETS_NAME is
unset, or when the GetSecretValue call fails (fail open onto the process
environment so a Secrets Manager outage does not take down AI Day).
"""

from __future__ import annotations

import json
import logging
import os
from typing import Dict, Iterable, Mapping, Optional

logger = logging.getLogger(__name__)

# Only these keys are copied from the secret into os.environ. Extra JSON
# fields in the secret are ignored so a typo cannot clobber PATH, HOME, etc.
SECRET_KEYS = frozenset({
    "SECRET_KEY",
    "COGNITO_CLIENT_SECRET",
    "ENCRYPTION_KEY",
    "SPLUNK_AO_O11Y_TOKEN",
    "MERAKI_SHARED_API_KEY",
    "SERVICENOW_USER",
    "SERVICENOW_PASSWORD",
    "SERVICENOW_INSTANCE",
    "SERVICENOW_CLIENT_ID",
    "SERVICENOW_CLIENT_SECRET",
    "SHAREPOINT_CLIENT_SECRET",
    "SHAREPOINT_COOKIE",
})

_PLACEHOLDER_VALUES = frozenset({"", "placeholder", "changeme", "your-client-secret"})

_loaded_from: Optional[str] = None


def _truthy(raw: Optional[str]) -> bool:
    return (raw or "").strip().lower() in ("1", "true", "yes", "on")


def _usable(value: object) -> bool:
    if not isinstance(value, str):
        return False
    return value.strip() not in _PLACEHOLDER_VALUES


def _client(region: str):
    import boto3
    return boto3.client("secretsmanager", region_name=region)


def _fetch(name: str, region: str) -> Dict[str, str]:
    raw = _client(region).get_secret_value(SecretId=name).get("SecretString") or ""
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("secret JSON must be an object of key/value strings")
    out: Dict[str, str] = {}
    for key, value in data.items():
        if key in SECRET_KEYS and isinstance(value, str):
            out[key] = value
    return out


def load_app_secrets() -> None:
    """Overlay Secrets Manager values onto os.environ. Call once at process start,
    after load_dotenv() and before any module snapshots env vars."""
    global _loaded_from
    if _truthy(os.getenv("APP_SECRETS_DISABLED")):
        logger.info("APP_SECRETS_DISABLED set; skipping Secrets Manager")
        return
    name = (os.getenv("APP_SECRETS_NAME") or "").strip()
    if not name:
        return
    region = (os.getenv("APP_SECRETS_REGION") or "us-east-1").strip()
    try:
        data = _fetch(name, region)
    except Exception:
        logger.exception(
            "Secrets Manager read failed for %s; keeping process environment",
            name,
        )
        return
    applied = []
    for key in sorted(SECRET_KEYS):
        value = data.get(key)
        if not _usable(value):
            continue
        os.environ[key] = value
        applied.append(key)
    _loaded_from = name
    logger.info(
        "Loaded %d secrets from Secrets Manager (%s): %s",
        len(applied),
        name,
        ",".join(applied) if applied else "(none usable)",
    )


def upsert_app_secrets(updates: Mapping[str, str]) -> Iterable[str]:
    """Merge allowlisted keys into the JSON secret. Returns keys written.

    Used by the admin settings path so Cognito/encryption updates land in
    Secrets Manager instead of plaintext `.env`. No-op when APP_SECRETS_NAME
    is unset (local/dev).
    """
    name = (os.getenv("APP_SECRETS_NAME") or "").strip()
    if not name:
        return []
    region = (os.getenv("APP_SECRETS_REGION") or "us-east-1").strip()
    payload = {k: v for k, v in updates.items() if k in SECRET_KEYS and isinstance(v, str)}
    if not payload:
        return []
    try:
        try:
            current = _fetch(name, region)
        except Exception:
            current = {}
        current.update(payload)
        _client(region).put_secret_value(
            SecretId=name,
            SecretString=json.dumps(current),
        )
        for key, value in payload.items():
            if _usable(value):
                os.environ[key] = value
        logger.info(
            "Updated %d secrets in Secrets Manager (%s): %s",
            len(payload),
            name,
            ",".join(sorted(payload)),
        )
        return sorted(payload)
    except Exception:
        logger.exception("Secrets Manager write failed for %s", name)
        raise
