"""
DynamoDB operations for managing user MCP credentials.
Handles encryption/decryption, connectivity testing, and credential lifecycle.
"""

import os
import json
import logging
import time
from typing import Dict, Optional, Tuple
import boto3
from botocore.exceptions import ClientError

from crypto import encrypt_token, decrypt_token, EncryptionError
from mcp_client import list_mcp_tools, MCPClientError, THOUSANDEYES_MCP_URL, MERAKI_MCP_URL

logger = logging.getLogger(__name__)

# Initialize DynamoDB resource
dynamodb = boto3.resource('dynamodb', region_name=os.getenv('DYNAMODB_REGION', 'us-east-1'))
table_name = os.getenv('DYNAMODB_TABLE', 'AIAssuranceLab-UserMCPCredentials')
classes_table_name = os.getenv('DYNAMODB_CLASSES_TABLE', 'AIAssuranceLab-Classes')


def get_table():
    """Get the DynamoDB table resource."""
    try:
        return dynamodb.Table(table_name)
    except Exception as e:
        logger.error(f"Failed to get DynamoDB table: {e}")
        raise


def get_classes_table():
    """Get the Classes DynamoDB table resource."""
    try:
        return dynamodb.Table(classes_table_name)
    except Exception as e:
        logger.error(f"Failed to get Classes DynamoDB table: {e}")
        raise


class DynamoDBError(Exception):
    """Custom exception for DynamoDB operations."""
    pass


def save_user_credentials(
    email: str,
    te_token: Optional[str] = None,
    meraki_token: Optional[str] = None,
    meraki_org_id: Optional[str] = None,
    splunk_url: Optional[str] = None,
    splunk_token: Optional[str] = None,
    splunk_skip_tls_verify: Optional[bool] = None,
    company: Optional[str] = None,
    class_id: Optional[str] = None,
    te_account_group_id: Optional[str] = None,
    te_user_id: Optional[str] = None,
    pod: Optional[int] = None,
) -> bool:
    """
    Save or update a user's encrypted MCP credentials.
    
    Args:
        email: User's email address (partition key)
        te_token: ThousandEyes API token (optional, only update if provided)
        meraki_token: Meraki API token (optional, only update if provided)
        meraki_org_id: Meraki Organization ID (optional). The Meraki MCP server's tools
            require an org ID for almost every call, and there's no "list my
            organizations" shortcut in its semantic_search/execute_api pair, so we
            store this once and inject it into the chat system prompt instead of
            making the student paste it into every message.
        splunk_url: Splunk MCP server URL - varies per student/facilitator (optional)
        splunk_token: Splunk MCP server auth token/API key, if the server requires one (optional)
        splunk_skip_tls_verify: If True, skip TLS certificate verification when connecting to
            the Splunk MCP server (optional). Only meant for self-hosted servers with a
            self-signed cert (e.g. Splunk "Show" training instances) - an explicit per-user
            opt-in, never a default, and never applies to ThousandEyes/Meraki.
        
    Returns:
        bool: True if successful
        
    Raises:
        DynamoDBError: If save operation fails
    """
    if not email:
        raise DynamoDBError("Email is required")
    
    try:
        table = get_table()
        current_time = int(time.time())
        
        # Prepare update expression and values (single SET clause, comma-separated assignments)
        set_clauses = ["updated_at = :updated_at"]
        expr_values = {":updated_at": current_time}
        
        # Add new credentials to the update
        if te_token:
            try:
                encrypted_te = encrypt_token(te_token, email)
                set_clauses.append("thousandeyes_token = :te_token")
                expr_values[":te_token"] = encrypted_te
            except EncryptionError as e:
                logger.error(f"Failed to encrypt ThousandEyes token for {email}: {e}")
                raise DynamoDBError(f"Failed to encrypt ThousandEyes token: {str(e)}")
        
        if meraki_token:
            try:
                encrypted_meraki = encrypt_token(meraki_token, email)
                set_clauses.append("meraki_token = :meraki_token")
                expr_values[":meraki_token"] = encrypted_meraki
            except EncryptionError as e:
                logger.error(f"Failed to encrypt Meraki token for {email}: {e}")
                raise DynamoDBError(f"Failed to encrypt Meraki token: {str(e)}")
        
        # Org ID isn't a secret, so store it in plain text alongside the encrypted token.
        if meraki_org_id:
            set_clauses.append("meraki_org_id = :meraki_org_id")
            expr_values[":meraki_org_id"] = meraki_org_id
        
        # Splunk's MCP server URL differs per student (local laptop, tunnel, or
        # facilitator-hosted), so unlike ThousandEyes/Meraki it's part of what
        # each user configures. The URL isn't a secret, so store it in plain
        # text; the token/API key (if the server requires one) is encrypted.
        if splunk_url:
            set_clauses.append("splunk_mcp_url = :splunk_url")
            expr_values[":splunk_url"] = splunk_url
        
        if splunk_token:
            try:
                encrypted_splunk = encrypt_token(splunk_token, email)
                set_clauses.append("splunk_token = :splunk_token")
                expr_values[":splunk_token"] = encrypted_splunk
            except EncryptionError as e:
                logger.error(f"Failed to encrypt Splunk token for {email}: {e}")
                raise DynamoDBError(f"Failed to encrypt Splunk token: {str(e)}")
        
        # Not a secret - just a connection setting, so stored in plain text.
        # Checked with `is not None` (not truthiness) so explicitly saving
        # False (turning the option back off) actually persists.
        if splunk_skip_tls_verify is not None:
            set_clauses.append("splunk_skip_tls_verify = :splunk_skip_tls_verify")
            expr_values[":splunk_skip_tls_verify"] = splunk_skip_tls_verify

        # Roster/class metadata - not secrets, stored in plain text alongside
        # the existing credential fields so the class-scheduling feature
        # doesn't need a second per-student table.
        if company:
            set_clauses.append("company = :company")
            expr_values[":company"] = company

        if class_id:
            set_clauses.append("class_id = :class_id")
            expr_values[":class_id"] = class_id

        if te_account_group_id:
            set_clauses.append("te_account_group_id = :te_account_group_id")
            expr_values[":te_account_group_id"] = te_account_group_id

        if te_user_id:
            set_clauses.append("te_user_id = :te_user_id")
            expr_values[":te_user_id"] = te_user_id

        # Workshop pod number. 0 is not a valid pod; only persist a real assignment.
        if pod is not None:
            set_clauses.append("pod = :pod")
            expr_values[":pod"] = int(pod)

        # Set created_at if this is the first save
        set_clauses.insert(0, "#created = if_not_exists(#created, :created_at)")
        expr_values[":created_at"] = current_time
        update_expr = "SET " + ", ".join(set_clauses)
        
        # Use AttributeNamePlaceholder to avoid conflicts with reserved words
        attr_names = {"#created": "created_at"}
        
        table.update_item(
            Key={"email": email},
            UpdateExpression=update_expr,
            ExpressionAttributeValues=expr_values,
            ExpressionAttributeNames=attr_names
        )
        
        logger.info(f"Successfully saved credentials for {email}")
        return True
    
    except ClientError as e:
        error_code = e.response['Error']['Code']
        logger.error(f"DynamoDB error for {email}: {error_code} - {e}")
        raise DynamoDBError(f"DynamoDB error: {error_code}")
    except DynamoDBError:
        raise
    except Exception as e:
        logger.error(f"Unexpected error saving credentials for {email}: {e}")
        raise DynamoDBError(f"Failed to save credentials: {str(e)}")


def get_user_credentials(email: str) -> Dict:
    """
    Retrieve and decrypt a user's MCP credentials.
    Returns empty dict if user has no credentials stored.
    
    Args:
        email: User's email address
        
    Returns:
        Dict with keys: te_token, meraki_token, te_connected, meraki_connected, created_at, updated_at
        
    Raises:
        DynamoDBError: If retrieval fails
    """
    if not email:
        raise DynamoDBError("Email is required")
    
    try:
        table = get_table()
        response = table.get_item(Key={"email": email})
        
        if 'Item' not in response:
            # User has no credentials yet
            return {
                "te_token": None,
                "meraki_token": None,
                "meraki_org_id": None,
                "splunk_url": None,
                "splunk_token": None,
                "te_connected": False,
                "meraki_connected": False,
                "splunk_connected": False,
                "splunk_skip_tls_verify": False,
                "created_at": None,
                "updated_at": None,
                "company": None,
                "class_id": None,
                "te_account_group_id": None,
                "te_user_id": None,
                "pod": None,
                "disabled": False
            }
        
        item = response['Item']
        result = {
            "te_connected": item.get("te_connected", False),
            "meraki_connected": item.get("meraki_connected", False),
            "meraki_org_id": item.get("meraki_org_id"),
            "splunk_connected": item.get("splunk_connected", False),
            "splunk_url": item.get("splunk_mcp_url"),
            "splunk_skip_tls_verify": bool(item.get("splunk_skip_tls_verify", False)),
            "created_at": item.get("created_at"),
            "updated_at": item.get("updated_at"),
            "company": item.get("company"),
            "class_id": item.get("class_id"),
            "te_account_group_id": item.get("te_account_group_id"),
            "te_user_id": item.get("te_user_id"),
            "pod": int(item["pod"]) if item.get("pod") is not None else None,
            "disabled": bool(item.get("disabled", False))
        }
        
        # Decrypt tokens
        try:
            if "thousandeyes_token" in item and item["thousandeyes_token"]:
                result["te_token"] = decrypt_token(item["thousandeyes_token"], email)
            else:
                result["te_token"] = None
        except EncryptionError as e:
            logger.warning(f"Failed to decrypt ThousandEyes token for {email}: {e}")
            result["te_token"] = None
        
        try:
            if "meraki_token" in item and item["meraki_token"]:
                result["meraki_token"] = decrypt_token(item["meraki_token"], email)
            else:
                result["meraki_token"] = None
        except EncryptionError as e:
            logger.warning(f"Failed to decrypt Meraki token for {email}: {e}")
            result["meraki_token"] = None
        
        try:
            if "splunk_token" in item and item["splunk_token"]:
                result["splunk_token"] = decrypt_token(item["splunk_token"], email)
            else:
                result["splunk_token"] = None
        except EncryptionError as e:
            logger.warning(f"Failed to decrypt Splunk token for {email}: {e}")
            result["splunk_token"] = None
        
        return result
    
    except ClientError as e:
        error_code = e.response['Error']['Code']
        logger.error(f"DynamoDB error retrieving credentials for {email}: {error_code}")
        raise DynamoDBError(f"DynamoDB error: {error_code}")
    except DynamoDBError:
        raise
    except Exception as e:
        logger.error(f"Unexpected error retrieving credentials for {email}: {e}")
        raise DynamoDBError(f"Failed to retrieve credentials: {str(e)}")


def test_te_connectivity(email: str) -> Dict:
    """
    Test ThousandEyes connectivity by listing tools on the real ThousandEyes
    MCP server (https://api.thousandeyes.com/mcp) with the user's token.
    This matches exactly what the chat feature uses, so a passing test here
    guarantees the chat's tool-calling will work.
    
    Args:
        email: User's email address
        
    Returns:
        Dict with keys: valid (bool), error (str, optional), tool_count (int, optional)
        
    Raises:
        DynamoDBError: If credential retrieval fails
    """
    try:
        credentials = get_user_credentials(email)
        token = credentials.get("te_token")
        
        if not token:
            return {"valid": False, "error": "ThousandEyes token not configured"}
        
        try:
            tools = list_mcp_tools(THOUSANDEYES_MCP_URL, token)
            logger.info(f"ThousandEyes MCP connectivity test passed for {email} ({len(tools)} tools)")
            return {"valid": True, "tool_count": len(tools)}
        except MCPClientError as e:
            error_str = str(e)
            if "401" in error_str:
                logger.warning(f"ThousandEyes token invalid for {email}")
                return {"valid": False, "error": "Invalid or expired ThousandEyes token"}
            elif "403" in error_str:
                return {"valid": False, "error": "ThousandEyes token lacks the API Access permission required for the MCP server"}
            else:
                logger.error(f"ThousandEyes MCP connectivity test error for {email}: {e}")
                return {"valid": False, "error": f"ThousandEyes MCP server error: {error_str}"}
    
    except DynamoDBError as e:
        raise DynamoDBError(f"Failed to retrieve credentials: {str(e)}")


def test_meraki_connectivity(email: str) -> Dict:
    """
    Test Meraki connectivity by listing tools on the real Meraki MCP server
    (https://mcp.meraki.com/mcp) with the user's Dashboard API key.
    This matches exactly what the chat feature uses, so a passing test here
    guarantees the chat's tool-calling will work.
    
    Args:
        email: User's email address
        
    Returns:
        Dict with keys: valid (bool), error (str, optional), tool_count (int, optional)
        
    Raises:
        DynamoDBError: If credential retrieval fails
    """
    try:
        credentials = get_user_credentials(email)
        token = credentials.get("meraki_token")
        
        if not token:
            return {"valid": False, "error": "Meraki token not configured"}
        
        try:
            tools = list_mcp_tools(MERAKI_MCP_URL, token)
            logger.info(f"Meraki MCP connectivity test passed for {email} ({len(tools)} tools)")
            return {"valid": True, "tool_count": len(tools)}
        except MCPClientError as e:
            error_str = str(e)
            if "401" in error_str:
                logger.warning(f"Meraki token invalid for {email}")
                return {"valid": False, "error": "Invalid or expired Meraki Dashboard API key"}
            elif "403" in error_str:
                return {"valid": False, "error": "Meraki API key lacks required permissions"}
            else:
                logger.error(f"Meraki MCP connectivity test error for {email}: {e}")
                return {"valid": False, "error": f"Meraki MCP server error: {error_str}"}
    
    except DynamoDBError as e:
        raise DynamoDBError(f"Failed to retrieve credentials: {str(e)}")


def test_splunk_connectivity(email: str) -> Dict:
    """
    Test connectivity to the user's own Splunk MCP server. Unlike ThousandEyes
    and Meraki (fixed, Cisco-hosted URLs), each student's Splunk MCP server
    lives at a different URL - their own laptop (via a tunnel), or a shared
    host the facilitator provides. The auth token/API key is optional since
    some self-hosted servers don't require one.
    
    Args:
        email: User's email address
        
    Returns:
        Dict with keys: valid (bool), error (str, optional), tool_count (int, optional)
        
    Raises:
        DynamoDBError: If credential retrieval fails
    """
    try:
        credentials = get_user_credentials(email)
        url = credentials.get("splunk_url")
        token = credentials.get("splunk_token")
        skip_tls_verify = credentials.get("splunk_skip_tls_verify", False)
        
        if not url:
            return {"valid": False, "error": "Splunk MCP server URL not configured"}
        
        try:
            tools = list_mcp_tools(url, token, require_token=False, verify_tls=not skip_tls_verify)
            logger.info(f"Splunk MCP connectivity test passed for {email} ({len(tools)} tools)")
            return {"valid": True, "tool_count": len(tools)}
        except MCPClientError as e:
            error_str = str(e)
            if "401" in error_str or "403" in error_str:
                return {"valid": False, "error": "Splunk MCP server rejected the auth token/API key"}
            elif "CERTIFICATE_VERIFY_FAILED" in error_str or "self-signed certificate" in error_str.lower():
                return {"valid": False, "error": (
                    "TLS certificate verification failed - this server is using a self-signed "
                    "certificate (common for Splunk \"Show\" training instances). Enable "
                    "\"Skip TLS certificate verification\" on the Splunk card and try again."
                )}
            else:
                logger.error(f"Splunk MCP connectivity test error for {email}: {e}")
                return {"valid": False, "error": f"Could not reach Splunk MCP server: {error_str}"}
    
    except DynamoDBError as e:
        raise DynamoDBError(f"Failed to retrieve credentials: {str(e)}")


def record_lab_activity(email: str, labs_matched: set, modules_used: set) -> None:
    """
    Best-effort recording of lab-progress signals for the live progress
    dashboard. Called from the chat endpoint on every message; failures here
    must never break the chat itself, so callers should wrap this in a
    try/except and just log a warning on error.

    Args:
        email: User's email address
        labs_matched: Set of lab checkpoint IDs detected in this message
            (e.g. {"te_lab1"}), may be empty.
        modules_used: Set of modules ('te', 'meraki', 'splunk') whose tools
            were actually invoked in this turn, may be empty.
    """
    if not email:
        return

    table = get_table()
    set_clauses = ["last_active_at = :now"]
    expr_values = {":now": int(time.time()), ":one": 1}
    add_clauses = ["chat_message_count :one"]

    if labs_matched:
        add_clauses.append("labs_completed :labs")
        expr_values[":labs"] = set(labs_matched)

    if modules_used:
        add_clauses.append("modules_used :modules")
        expr_values[":modules"] = set(modules_used)

    update_expr = "SET " + ", ".join(set_clauses) + " ADD " + ", ".join(add_clauses)

    table.update_item(
        Key={"email": email},
        UpdateExpression=update_expr,
        ExpressionAttributeValues=expr_values
    )


def record_token_usage(email: str, input_tokens: int, output_tokens: int) -> Dict[str, int]:
    """
    Atomically add this turn's Bedrock token usage to the student's running
    total - called once per chat turn from the chat endpoint. Real lab-day
    data (2026-10-13) showed a single thorough student can use 5M+ tokens
    across a full lab session (average ~72K input tokens per turn, since
    each turn resends the full accumulated conversation history plus tool
    results), which is what the 10M per-student budget below is sized
    against.

    Uses a DynamoDB ADD update expression, which is atomic server-side -
    safe even if a student somehow has two requests in flight at once,
    without needing a separate read-modify-write round trip. ReturnValues
    hands back the post-increment totals in the same call so the caller can
    include them in the chat response without a second read.

    Best-effort - callers should wrap this in a try/except so a DynamoDB
    hiccup never breaks the chat response the student is waiting on.

    Args:
        email: User's email address
        input_tokens: This turn's input token count (0 if unknown/missing)
        output_tokens: This turn's output token count (0 if unknown/missing)

    Returns:
        {"total_input_tokens": int, "total_output_tokens": int}
    """
    if not email or (not input_tokens and not output_tokens):
        return {"total_input_tokens": 0, "total_output_tokens": 0}

    table = get_table()
    response = table.update_item(
        Key={"email": email},
        UpdateExpression="ADD total_input_tokens :inp, total_output_tokens :out",
        ExpressionAttributeValues={
            ":inp": int(input_tokens or 0),
            ":out": int(output_tokens or 0)
        },
        ReturnValues="UPDATED_NEW"
    )
    attrs = response.get('Attributes', {})
    return {
        "total_input_tokens": int(attrs.get('total_input_tokens', 0)),
        "total_output_tokens": int(attrs.get('total_output_tokens', 0))
    }


def get_token_usage(email: str) -> Dict[str, int]:
    """
    Read a student's running token totals without modifying them - used to
    restore the usage badge on page load (e.g. after a refresh), since the
    chat endpoint only returns updated totals on its own responses.

    Returns:
        {"total_input_tokens": int, "total_output_tokens": int}
    """
    if not email:
        return {"total_input_tokens": 0, "total_output_tokens": 0}
    table = get_table()
    response = table.get_item(
        Key={"email": email},
        ProjectionExpression="total_input_tokens, total_output_tokens"
    )
    item = response.get('Item', {})
    return {
        "total_input_tokens": int(item.get('total_input_tokens', 0)),
        "total_output_tokens": int(item.get('total_output_tokens', 0))
    }


def get_progress_summary() -> Dict[str, Dict]:
    """
    Scan the credentials table for lab-progress fields for every student who
    has interacted with the app at least once (saved a credential or sent a
    chat message). Returns a dict keyed by lowercased email so callers can
    merge it with the Cognito user list.

    Returns:
        Dict[email] -> {
            labs_completed: list[str], modules_used: list[str],
            chat_message_count: int, last_active_at: int|None,
            te_connected/meraki_connected/splunk_connected: bool
        }
    """
    table = get_table()
    result = {}
    scan_kwargs = {}
    while True:
        response = table.scan(**scan_kwargs)
        for item in response.get('Items', []):
            email = (item.get('email') or '').lower()
            if not email:
                continue
            result[email] = {
                "labs_completed": sorted(item.get("labs_completed") or []),
                "modules_used": sorted(item.get("modules_used") or []),
                "chat_message_count": int(item.get("chat_message_count") or 0),
                "last_active_at": item.get("last_active_at"),
                "te_connected": bool(item.get("te_connected", False)),
                "meraki_connected": bool(item.get("meraki_connected", False)),
                "splunk_connected": bool(item.get("splunk_connected", False)),
                "prospect_count": len(item.get("prospects") or []),
                "total_tokens": int(item.get("total_input_tokens") or 0) + int(item.get("total_output_tokens") or 0),
            }
        last_key = response.get('LastEvaluatedKey')
        if not last_key:
            break
        scan_kwargs['ExclusiveStartKey'] = last_key

    return result


def record_prospect(email: str, name: str, urls: list) -> None:
    """
    Record a prospect/company name a student researched during the
    ThousandEyes "Prospect Demo" lab (LAB 1), extracted from their chat
    message. Best-effort - callers should wrap this in a try/except so a
    DynamoDB hiccup never breaks the chat response.

    Appends to a list attribute rather than a set, since we want to keep the
    URLs and timestamp alongside each name (and a student may legitimately
    research the same prospect twice at different times).

    Args:
        email: User's email address
        name: Prospect/company name extracted from the message
        urls: List of URLs the student pasted alongside the prospect name
    """
    if not email or not name:
        return

    table = get_table()
    entry = {
        "name": name,
        "urls": urls or [],
        "recorded_at": int(time.time())
    }

    table.update_item(
        Key={"email": email},
        UpdateExpression="SET prospects = list_append(if_not_exists(prospects, :empty), :entry)",
        ExpressionAttributeValues={
            ":empty": [],
            ":entry": [entry]
        }
    )


def get_all_prospects() -> list:
    """
    Scan the credentials table for every recorded prospect across all
    students, for the proctor-facing sales-lead register. Returns a flat
    list sorted newest-first.

    Returns:
        List of {email, name, urls, recorded_at} dicts.
    """
    table = get_table()
    results = []
    scan_kwargs = {"ProjectionExpression": "email, prospects"}
    while True:
        response = table.scan(**scan_kwargs)
        for item in response.get('Items', []):
            email = item.get('email')
            for p in (item.get('prospects') or []):
                results.append({
                    "email": email,
                    "name": p.get("name"),
                    "urls": list(p.get("urls") or []),
                    "recorded_at": p.get("recorded_at")
                })
        last_key = response.get('LastEvaluatedKey')
        if not last_key:
            break
        scan_kwargs['ExclusiveStartKey'] = last_key

    results.sort(key=lambda r: r.get('recorded_at') or 0, reverse=True)
    return results


def record_feedback(email: str, checkpoint_id: str, module: str, text: str) -> None:
    """
    Record a student's reply to the end-of-module feedback nudge (shown once
    per student per module-finishing checkpoint - see maybeShowFeedbackNudge
    in lab.html). Stored the same way as record_prospect: appended to a list
    attribute on the student's own credentials item, so it shows up
    alongside everything else proctors already view per-student, with no
    new table needed.

    Best-effort - callers should wrap this in a try/except so a DynamoDB
    hiccup never breaks the chat response the student is waiting on.

    Args:
        email: User's email address
        checkpoint_id: The LAB_CHECKPOINTS id that triggered the nudge
            (e.g. 'te_lab5'), so a proctor can see which module/story this
            feedback is about.
        module: The module the checkpoint belongs to ('te'/'meraki'/'splunk').
        text: The student's actual reply text.
    """
    if not email or not text:
        return

    table = get_table()
    entry = {
        "checkpoint_id": checkpoint_id or "",
        "module": module or "",
        "text": text,
        "recorded_at": int(time.time())
    }

    table.update_item(
        Key={"email": email},
        UpdateExpression="SET feedback = list_append(if_not_exists(feedback, :empty), :entry)",
        ExpressionAttributeValues={
            ":empty": [],
            ":entry": [entry]
        }
    )


def get_all_feedback() -> list:
    """
    Scan the credentials table for every recorded end-of-module feedback
    reply across all students, for the proctor-facing feedback view.
    Returns a flat list sorted newest-first.

    Returns:
        List of {email, checkpoint_id, module, text, recorded_at} dicts.
    """
    table = get_table()
    results = []
    scan_kwargs = {"ProjectionExpression": "email, feedback"}
    while True:
        response = table.scan(**scan_kwargs)
        for item in response.get('Items', []):
            email = item.get('email')
            for f in (item.get('feedback') or []):
                results.append({
                    "email": email,
                    "checkpoint_id": f.get("checkpoint_id"),
                    "module": f.get("module"),
                    "text": f.get("text"),
                    "recorded_at": f.get("recorded_at")
                })
        last_key = response.get('LastEvaluatedKey')
        if not last_key:
            break
        scan_kwargs['ExclusiveStartKey'] = last_key

    results.sort(key=lambda r: r.get('recorded_at') or 0, reverse=True)
    return results


def record_message_rating(email: str, feedback_id: str, liked: bool) -> None:
    """
    Record a student's thumbs up/down on one assistant chat response (see
    buildFeedbackButtons in lab.html). Stored the same append-to-list
    pattern as record_feedback/record_prospect above - no new table needed.

    Originally this was meant to go to Splunk AO as an annotation-queue
    rating, but Splunk's annotation-queue "add records by ID" endpoint
    rejects live production agent-stream records as not found (confirmed
    via direct SSM testing against the real API, 2026-11-10 - a pre-GA
    platform limitation, not something fixable client-side). Storing it
    ourselves is simpler and gives proctors the same visibility anyway.

    Best-effort - callers should wrap this in a try/except so a DynamoDB
    hiccup never breaks the chat response the student is waiting on.

    Args:
        email: User's email address
        feedback_id: The Splunk AO LLM span id the student is reacting to
            (still captured/sent for a possible future Splunk-side retry,
            even though it isn't used to call Splunk today).
        liked: True for thumbs up, False for thumbs down.
    """
    if not email or not feedback_id:
        return

    table = get_table()
    entry = {
        "feedback_id": feedback_id,
        "liked": bool(liked),
        "recorded_at": int(time.time())
    }

    table.update_item(
        Key={"email": email},
        UpdateExpression="SET message_ratings = list_append(if_not_exists(message_ratings, :empty), :entry)",
        ExpressionAttributeValues={
            ":empty": [],
            ":entry": [entry]
        }
    )


def get_all_message_ratings() -> list:
    """
    Scan the credentials table for every recorded thumbs up/down rating
    across all students, for the proctor-facing feedback view. Returns a
    flat list sorted newest-first.

    Returns:
        List of {email, feedback_id, liked, recorded_at} dicts.
    """
    table = get_table()
    results = []
    scan_kwargs = {"ProjectionExpression": "email, message_ratings"}
    while True:
        response = table.scan(**scan_kwargs)
        for item in response.get('Items', []):
            email = item.get('email')
            for r in (item.get('message_ratings') or []):
                results.append({
                    "email": email,
                    "feedback_id": r.get("feedback_id"),
                    "liked": r.get("liked"),
                    "recorded_at": r.get("recorded_at")
                })
        last_key = response.get('LastEvaluatedKey')
        if not last_key:
            break
        scan_kwargs['ExclusiveStartKey'] = last_key

    results.sort(key=lambda r: r.get('recorded_at') or 0, reverse=True)
    return results


def update_connection_status(email: str, service: str, connected: bool) -> bool:
    """
    Update the connection status for a service.
    
    Args:
        email: User's email address
        service: Service name ('thousandeyes', 'meraki', or 'splunk')
        connected: True if connected, False if disconnected
        
    Returns:
        bool: True if successful
        
    Raises:
        DynamoDBError: If update fails
    """
    if service not in ["thousandeyes", "meraki", "splunk"]:
        raise DynamoDBError(f"Unknown service: {service}")
    
    if not email:
        raise DynamoDBError("Email is required")
    
    try:
        table = get_table()
        
        attr_name = {
            "thousandeyes": "te_connected",
            "meraki": "meraki_connected",
            "splunk": "splunk_connected"
        }[service]
        
        table.update_item(
            Key={"email": email},
            UpdateExpression=f"SET {attr_name} = :status, updated_at = :updated_at",
            ExpressionAttributeValues={
                ":status": connected,
                ":updated_at": int(time.time())
            }
        )
        
        logger.info(f"Updated {service} connection status to {connected} for {email}")
        return True
    
    except ClientError as e:
        error_code = e.response['Error']['Code']
        logger.error(f"DynamoDB error updating status for {email}: {error_code}")
        raise DynamoDBError(f"DynamoDB error: {error_code}")
    except Exception as e:
        logger.error(f"Unexpected error updating status for {email}: {e}")
        raise DynamoDBError(f"Failed to update status: {str(e)}")


def delete_user_credentials(email: str, service: str) -> bool:
    """
    Delete a user's credential for a specific service.
    
    Args:
        email: User's email address
        service: Service name ('thousandeyes', 'meraki', or 'splunk')
        
    Returns:
        bool: True if successful
        
    Raises:
        DynamoDBError: If delete fails
    """
    if service not in ["thousandeyes", "meraki", "splunk"]:
        raise DynamoDBError(f"Unknown service: {service}")
    
    if not email:
        raise DynamoDBError("Email is required")
    
    try:
        table = get_table()
        
        if service == "thousandeyes":
            remove_attrs = ["thousandeyes_token"]
            status_attr = "te_connected"
        elif service == "meraki":
            remove_attrs = ["meraki_token", "meraki_org_id"]
            status_attr = "meraki_connected"
        else:
            remove_attrs = ["splunk_token", "splunk_mcp_url", "splunk_skip_tls_verify"]
            status_attr = "splunk_connected"
        
        remove_expr = "REMOVE " + ", ".join(remove_attrs)
        
        table.update_item(
            Key={"email": email},
            UpdateExpression=f"{remove_expr} SET {status_attr} = :false, updated_at = :updated_at",
            ExpressionAttributeValues={
                ":false": False,
                ":updated_at": int(time.time())
            }
        )
        
        logger.info(f"Deleted {service} credential for {email}")
        return True
    
    except ClientError as e:
        error_code = e.response['Error']['Code']
        logger.error(f"DynamoDB error deleting credential for {email}: {error_code}")
        raise DynamoDBError(f"DynamoDB error: {error_code}")
    except Exception as e:
        logger.error(f"Unexpected error deleting credential for {email}: {e}")
        raise DynamoDBError(f"Failed to delete credential: {str(e)}")


def clear_te_provisioning(email: str) -> bool:
    """Remove the te_account_group_id/te_user_id attributes after a proctor
    has torn down that student's ThousandEyes resources. A plain
    save_user_credentials() call can't do this - its fields are only ever
    set when truthy, by design, so partial credential updates never
    accidentally blank out an unrelated field."""
    if not email:
        raise DynamoDBError("Email is required")
    try:
        table = get_table()
        table.update_item(
            Key={"email": email},
            UpdateExpression="REMOVE te_account_group_id, te_user_id SET updated_at = :updated_at",
            ExpressionAttributeValues={":updated_at": int(time.time())}
        )
        return True
    except ClientError as e:
        error_code = e.response['Error']['Code']
        logger.error(f"DynamoDB error clearing TE provisioning for {email}: {error_code}")
        raise DynamoDBError(f"DynamoDB error: {error_code}")


def set_disabled(email: str, disabled: bool) -> bool:
    """Mark (or clear) the soft-disabled flag for one student's roster
    record. This mirrors whatever the caller has just done to their Cognito
    login (admin_disable_user/admin_enable_user) - it's a display/roster
    flag only, not itself an access control (Cognito is what actually
    blocks login), so it can never fall out of sync in a way that grants
    access; at worst it just under/over-reports status until refreshed.
    """
    if not email:
        raise DynamoDBError("Email is required")
    try:
        table = get_table()
        table.update_item(
            Key={"email": email},
            UpdateExpression="SET disabled = :disabled, updated_at = :updated_at",
            ExpressionAttributeValues={":disabled": disabled, ":updated_at": int(time.time())}
        )
        return True
    except ClientError as e:
        error_code = e.response['Error']['Code']
        logger.error(f"DynamoDB error setting disabled for {email}: {error_code}")
        raise DynamoDBError(f"DynamoDB error: {error_code}")


def list_credentials_by_class(class_id: str) -> list:
    """Scan the credentials table for every student roster record tagged
    with class_id. Used by the class roster/disable/TE-cleanup admin
    actions. Returns decrypted-free summaries (no tokens) - just the
    roster-relevant fields.
    """
    if not class_id:
        return []
    table = get_table()
    results = []
    scan_kwargs = {}
    while True:
        response = table.scan(**scan_kwargs)
        for item in response.get('Items', []):
            if item.get('class_id') != class_id:
                continue
            results.append({
                "email": item.get('email'),
                "company": item.get('company'),
                "disabled": bool(item.get('disabled', False)),
                "te_account_group_id": item.get('te_account_group_id'),
                "te_user_id": item.get('te_user_id'),
                "pod": int(item["pod"]) if item.get("pod") is not None else None,
                "te_connected": bool(item.get('te_connected', False)),
                "meraki_connected": bool(item.get('meraki_connected', False)),
                "splunk_connected": bool(item.get('splunk_connected', False)),
            })
        last_key = response.get('LastEvaluatedKey')
        if not last_key:
            break
        scan_kwargs['ExclusiveStartKey'] = last_key
    return results


# ============================================================================
# Class scheduling
# ============================================================================

def create_class(class_id: str, name: str, location: str, class_date: str,
                  join_token: str, created_by: str, track: str = "aiday") -> bool:
    """Create a new scheduled class. class_date is stored as a plain string
    (e.g. 'YYYY-MM-DD') - display formatting only, not used for any
    automatic disable logic (disabling is always a manual proctor action).

    `track` is `aiday` (default, live MCP), `ws1`, `ws2`, or `ws3`. Missing track on
    older rows is treated as aiday by workshop_bridge.normalize_track().
    """
    table = get_classes_table()
    now = int(time.time())
    table.put_item(Item={
        "class_id": class_id,
        "name": name,
        "location": location or "",
        "class_date": class_date or "",
        "status": "scheduled",
        "join_token": join_token,
        "created_by": created_by,
        "created_at": now,
        "updated_at": now,
        "track": track or "aiday",
        "next_pod": 0,
    })
    return True


def allocate_pod(class_id: str) -> int:
    """Atomically assign the next pod number on this class (1, 2, 3, …)."""
    if not class_id:
        raise DynamoDBError("class_id is required to allocate a pod")
    table = get_classes_table()
    response = table.update_item(
        Key={"class_id": class_id},
        UpdateExpression="ADD next_pod :one",
        ExpressionAttributeValues={":one": 1},
        ReturnValues="UPDATED_NEW",
    )
    return int(response["Attributes"]["next_pod"])


def get_class(class_id: str) -> Optional[Dict]:
    table = get_classes_table()
    response = table.get_item(Key={"class_id": class_id})
    return response.get('Item')


def get_class_by_join_token(join_token: str) -> Optional[Dict]:
    """Look up a class by its public join token (used by the QR/self-registration
    flow). Small table, full scan is fine at this scale (dozens of classes)."""
    if not join_token:
        return None
    table = get_classes_table()
    scan_kwargs = {}
    while True:
        response = table.scan(**scan_kwargs)
        for item in response.get('Items', []):
            if item.get('join_token') == join_token:
                return item
        last_key = response.get('LastEvaluatedKey')
        if not last_key:
            return None
        scan_kwargs['ExclusiveStartKey'] = last_key


def list_classes() -> list:
    table = get_classes_table()
    results = []
    scan_kwargs = {}
    while True:
        response = table.scan(**scan_kwargs)
        results.extend(response.get('Items', []))
        last_key = response.get('LastEvaluatedKey')
        if not last_key:
            break
        scan_kwargs['ExclusiveStartKey'] = last_key
    results.sort(key=lambda c: c.get('class_date') or '', reverse=True)
    return results


def update_class_status(class_id: str, status: str) -> bool:
    table = get_classes_table()
    table.update_item(
        Key={"class_id": class_id},
        UpdateExpression="SET #s = :status, updated_at = :updated_at",
        ExpressionAttributeNames={"#s": "status"},
        ExpressionAttributeValues={":status": status, ":updated_at": int(time.time())}
    )
    return True


def delete_class(class_id: str) -> bool:
    table = get_classes_table()
    table.delete_item(Key={"class_id": class_id})
    return True
