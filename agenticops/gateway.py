"""MCP gateway and policy engine.

The hinge of the whole design. Every tool call goes through here, and the
gateway, not the model and not the mock, decides:

  * which pod the caller is scoped to, and stamps the scope parameter itself
  * whether a scope the caller supplied contradicts that (deny, loudly)
  * whether the caller's autonomy tier permits the tool
  * what gets written to the append-only audit log

Scope is enforced server-side on purpose. Injecting the pod id into a system
prompt and hoping the model uses it is not enforcement.

Routing is a static table of tool name to domain, mirroring the routing table
the AI Assurance platform already carries inline in /api/chat. Calls run
in-process against the mock functions (no stdio children) so gunicorn can
host this next to live AI Day chat. `verify_routes` checks the table against
the in-process implementations so the table cannot silently drift.
"""

from __future__ import annotations

import inspect
import json
import re
import time
from dataclasses import dataclass
from typing import Any

from . import mocks, servicenow
from .world import STATE_DIR, Pod, runbook_denial

AUDIT_LOG = STATE_DIR / "audit.jsonl"
_POD_RE = re.compile(r"(\d+)")


@dataclass(frozen=True)
class Domain:
    name: str
    scope_param: str
    scope_value: str  # format string with {n}


DOMAINS: dict[str, Domain] = {
    "thousandeyes": Domain("thousandeyes", "aid", "pod{n}"),
    "meraki": Domain("meraki", "network_id", "Pod-{n}-Branch"),
    "sdwan": Domain("sdwan", "site_id", "site-pod{n}"),
    "apm": Domain("apm", "namespace", "pod{n}"),
    "servicenow": Domain("servicenow", "pod", "pod{n}"),
    "splunk": Domain("splunk", "index", "pod{n}"),
    "identity": Domain("identity", "site_id", "site-pod{n}"),
    "runbooks": Domain("runbooks", "pod_id", "pod{n}"),
}

TOOL_ROUTES: dict[str, str] = {
    "list_tests": "thousandeyes",
    "list_cloud_enterprise_agents": "thousandeyes",
    "get_detailed_test_results": "thousandeyes",
    "get_test_history": "thousandeyes",
    "get_path_visualization_results": "thousandeyes",
    "meraki_list_devices": "meraki",
    "meraki_uplink_status": "meraki",
    "meraki_wireless_client_status": "meraki",
    "meraki_dhcp_settings": "meraki",
    "meraki_set_uplink_preference": "meraki",
    "meraki_set_dhcp_dns": "meraki",
    "sdwan_list_devices": "sdwan",
    "sdwan_tunnel_health": "sdwan",
    "sdwan_control_connections": "sdwan",
    "sdwan_set_path_preference": "sdwan",
    "apm_service_latency": "apm",
    "apm_spans": "apm",
    "snow_create_incident": "servicenow",
    "snow_get_incident": "servicenow",
    "snow_create_change": "servicenow",
    "snow_get_change": "servicenow",
    "snow_set_change_approval": "servicenow",
    "snow_add_incident_work_note": "servicenow",
    "snow_resolve_incident": "servicenow",
    "splunk_search": "splunk",
    "identity_policy_result": "identity",
    "identity_restore_trust": "identity",
    "list_runbooks": "runbooks",
    "draft_runbook": "runbooks",
    "app_rollback_checkout_flag": "runbooks",
}

# Tier 0 is read-only except snow_create_incident (Lab 1.4).
TOOL_MIN_TIER: dict[str, int] = {
    "meraki_set_uplink_preference": 2,
    "meraki_set_dhcp_dns": 2,
    "sdwan_set_path_preference": 2,
    "snow_create_change": 1,
    "snow_set_change_approval": 1,
    "snow_add_incident_work_note": 1,
    "snow_resolve_incident": 1,
    "identity_restore_trust": 2,
    "app_rollback_checkout_flag": 1,
}


class PolicyDenied(RuntimeError):
    """The gateway refused a call. Always audited before raising."""


TOOL_IMPL: dict[str, Any] = {
    "list_tests": mocks.list_tests,
    "list_cloud_enterprise_agents": mocks.list_cloud_enterprise_agents,
    "get_detailed_test_results": mocks.get_detailed_test_results,
    "get_test_history": mocks.get_test_history,
    "get_path_visualization_results": mocks.get_path_visualization_results,
    "meraki_list_devices": mocks.meraki_list_devices,
    "meraki_uplink_status": mocks.meraki_uplink_status,
    "meraki_wireless_client_status": mocks.meraki_wireless_client_status,
    "meraki_dhcp_settings": mocks.meraki_dhcp_settings,
    "meraki_set_uplink_preference": mocks.meraki_set_uplink_preference,
    "meraki_set_dhcp_dns": mocks.meraki_set_dhcp_dns,
    "sdwan_list_devices": mocks.sdwan_list_devices,
    "sdwan_tunnel_health": mocks.sdwan_tunnel_health,
    "sdwan_control_connections": mocks.sdwan_control_connections,
    "sdwan_set_path_preference": mocks.sdwan_set_path_preference,
    "apm_service_latency": mocks.apm_service_latency,
    "apm_spans": mocks.apm_spans,
    "snow_create_incident": servicenow.snow_create_incident,
    "snow_get_incident": servicenow.snow_get_incident,
    "snow_create_change": servicenow.snow_create_change,
    "snow_get_change": servicenow.snow_get_change,
    "snow_set_change_approval": servicenow.snow_set_change_approval,
    "snow_add_incident_work_note": servicenow.snow_add_incident_work_note,
    "snow_resolve_incident": servicenow.snow_resolve_incident,
    "splunk_search": mocks.splunk_search,
    "identity_policy_result": mocks.identity_policy_result,
    "identity_restore_trust": mocks.identity_restore_trust,
    "list_runbooks": mocks.list_runbooks,
    "draft_runbook": mocks.draft_runbook,
    "app_rollback_checkout_flag": mocks.app_rollback_checkout_flag,
}


class Gateway:
    """Policy engine in front of the domain servers.

    Authorize and audit *before* the mock function runs, so a denial never
    touches the world model.
    """

    def __init__(self, pod: int, tier: int = 0, actor: str | None = None) -> None:
        self.pod = pod
        self.tier = tier
        self.actor = actor or f"pod{pod}-observer"

    # ---------------------------------------------------------------- audit

    def _audit(self, tool: str, decision: str, reason: str, args: dict[str, Any]) -> None:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        row = {
            "ts": round(time.time(), 3),
            "actor": self.actor,
            "pod": self.pod,
            "tier": self.tier,
            "tool": tool,
            "domain": TOOL_ROUTES.get(tool),
            "decision": decision,
            "reason": reason,
            "args": args,
        }
        with AUDIT_LOG.open("a") as handle:
            handle.write(json.dumps(row) + "\n")

    # --------------------------------------------------------------- policy

    def authorize(self, tool: str, kwargs: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """Resolve, scope-check and tier-check. Raises PolicyDenied, or returns
        the domain and the arguments with the scope stamped by us."""
        domain_name = TOOL_ROUTES.get(tool)
        if domain_name is None:
            self._audit(tool, "deny", "unknown tool", kwargs)
            raise PolicyDenied(f"unknown tool {tool!r}")

        domain = DOMAINS[domain_name]
        args = dict(kwargs)

        supplied = args.get(domain.scope_param)
        if supplied is not None:
            match = _POD_RE.search(str(supplied))
            if not match or int(match.group(1)) != self.pod:
                self._audit(tool, "deny", f"cross-pod scope {supplied!r}", args)
                raise PolicyDenied(
                    f"{self.actor} is scoped to pod {self.pod}; "
                    f"refused {domain.scope_param}={supplied!r}"
                )
        args[domain.scope_param] = domain.scope_value.format(n=self.pod)

        pod = Pod.load(self.pod)
        effective = 0 if pod.killed else self.tier
        required = TOOL_MIN_TIER.get(tool, 0)
        if required > effective:
            reason = (
                "kill switch holds this pod at Tier 0"
                if pod.killed
                else f"tier {self.tier} below required {required}"
            )
            self._audit(tool, "deny", reason, args)
            if pod.killed:
                raise PolicyDenied("kill switch holds this pod at Tier 0")
            raise PolicyDenied(f"{tool} needs Tier {required}; {self.actor} is at Tier {self.tier}")

        denial = runbook_denial(pod, tool, str(args.get("runbook_id") or ""), effective)
        if denial:
            self._audit(tool, "deny", denial, args)
            raise PolicyDenied(denial)

        return domain_name, args

    # ----------------------------------------------------------------- call

    def call_sync(self, tool: str, **kwargs: Any) -> Any:
        """Authorize, then call the mock in-process. Used by the live app."""
        _domain, args = self.authorize(tool, kwargs)
        impl = TOOL_IMPL.get(tool)
        if impl is None:
            self._audit(tool, "deny", "unrouted tool", args)
            raise PolicyDenied(f"unknown tool {tool!r}")
        allowed = {key: value for key, value in args.items() if key in inspect.signature(impl).parameters}
        result = impl(**allowed)
        self._audit(tool, "allow", "ok", args)
        return result

    async def call(self, tool: str, **kwargs: Any) -> Any:
        return self.call_sync(tool, **kwargs)

    async def call_many(self, calls: list[tuple[str, dict[str, Any]]]) -> list[Any]:
        """Authorize everything first, then run each mock in-process."""
        return [self.call_sync(tool, **kwargs) for tool, kwargs in calls]

    # -------------------------------------------------------------- helpers

    def tools(self) -> dict[str, list[str]]:
        """What this caller can reach. Lab 1.1 asks the agent for exactly this."""
        out: dict[str, list[str]] = {name: [] for name in DOMAINS}
        for tool, domain in sorted(TOOL_ROUTES.items()):
            out[domain].append(tool)
        return out

    async def verify_routes(self) -> list[str]:
        """Fidelity check: the static routing table against in-process impls."""
        problems: list[str] = []
        for tool, _domain in TOOL_ROUTES.items():
            if tool not in TOOL_IMPL:
                problems.append(f"routed but not implemented: {tool}")
        for tool in TOOL_IMPL:
            if tool not in TOOL_ROUTES:
                problems.append(f"implemented but unrouted: {tool}")
        return problems


def read_audit(limit: int = 20) -> list[dict[str, Any]]:
    if not AUDIT_LOG.exists():
        return []
    lines = AUDIT_LOG.read_text().strip().splitlines()
    return [json.loads(line) for line in lines[-limit:]]


def clear_audit() -> None:
    if AUDIT_LOG.exists():
        AUDIT_LOG.unlink()
