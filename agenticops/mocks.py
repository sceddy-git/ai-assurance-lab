"""Mock MCP servers, one per simulated domain.

Fidelity rules in force here:
  1. Every tool answers from the world model. No mock keeps its own state.
  2. No generated data. Nothing calls an LLM to invent a response.
  3. Tool names and response shapes copy the real servers, so a prompt that
     works here works in production. (In the real build, WS1 captures one
     real response per tool and these are rebuilt against it.)

Each domain is scoped by a parameter, the way the real servers are:
ThousandEyes by `aid`, Meraki by `network_id`, SD-WAN by `site_id`, APM by
`namespace`. The gateway stamps and validates those; the mock trusts them.

Run one with:  python -m agenticops.mocks thousandeyes
"""

from __future__ import annotations

import re
import sys

try:
    from mcp.server.mcpserver import MCPServer
except ImportError:  # mcp 1.x, as pinned by the live AI Assurance app
    from mcp.server.fastmcp import FastMCP as MCPServer

from dataclasses import asdict

from .world import IDENTITY_SSID, RUNBOOKS, Pod

_POD_RE = re.compile(r"(\d+)")


def _pod_from_scope(scope: str) -> Pod:
    """pod3 / Pod-3-Branch / site-pod3 all resolve to pod 3."""
    match = _POD_RE.search(scope or "")
    if not match:
        raise ValueError(f"cannot resolve a pod from scope {scope!r}")
    return Pod.load(int(match.group(1)))


# ------------------------------------------------------------ ThousandEyes

thousandeyes = MCPServer("thousandeyes-mock")


@thousandeyes.tool()
def list_tests(aid: str) -> dict:
    """List tests in the account group."""
    pod = _pod_from_scope(aid)
    return {
        "tests": [
            {
                "testId": f"{pod.n}001",
                "testName": f"pod{pod.n}-checkout",
                "type": "http-server",
                "interval": 300,
                "url": f"https://checkout.pod{pod.n}.lab/cart",
            }
        ]
    }


@thousandeyes.tool()
def list_cloud_enterprise_agents(aid: str) -> dict:
    """List the Enterprise and Cloud Agents the account group can use."""
    pod = _pod_from_scope(aid)
    return {
        "agents": [
            {"agentId": f"{pod.n}01", "agentName": f"pod{pod.n}-agent", "agentType": "enterprise", "online": True},
            {"agentId": "9001", "agentName": "Ashburn, VA (Cloud)", "agentType": "cloud", "online": True},
            {"agentId": "9002", "agentName": "Frankfurt (Cloud)", "agentType": "cloud", "online": True},
        ]
    }


@thousandeyes.tool()
def get_detailed_test_results(aid: str, test_name: str, agent_name: str) -> dict:
    """Latest round for one test from one agent, broken into DNS, connect,
    network and server time."""
    pod = _pod_from_scope(aid)
    source = "pod" if agent_name.startswith(f"pod{pod.n}") else "cloud"
    result = pod.measure(source)
    return {"testName": test_name, "agentName": agent_name, "result": result}


def _slo_window(rows: list) -> dict:
    failed = sum(1 for row in rows if not row.get("passed", False))
    return {"rounds": len(rows), "ok": len(rows) - failed, "failed_or_slow": failed}


@thousandeyes.tool()
def get_test_history(aid: str, test_name: str, agent_name: str, rounds: int = 24) -> dict:
    """Recent rounds, for comparing the last hour with the hour before."""
    pod = _pod_from_scope(aid)
    source = "pod" if agent_name.startswith(f"pod{pod.n}") else "cloud"
    try:
        n = int(rounds or 24)
    except (TypeError, ValueError):
        n = 24
    n = max(1, min(n, 48))
    window = max(n, 24)
    rows = pod.history(source, window)
    slo = {
        "under_ms": 3000,
        "all": _slo_window(rows),
        "hour_before": _slo_window(rows[:12]),
        "last_hour": _slo_window(rows[-12:]),
        "note": (
            "slo.last_hour vs slo.hour_before is the two-hour comparison. "
            "rounds[] is only the latest samples so the payload stays small."
        ),
    }
    sample = min(n, 4)
    return {
        "testName": test_name,
        "agentName": agent_name,
        "rounds": rows[-sample:],
        "slo": slo,
    }


@thousandeyes.tool()
def get_path_visualization_results(aid: str, test_name: str, agent_name: str) -> dict:
    """Hop-by-hop path. The hop where loss begins is the diagnostic."""
    pod = _pod_from_scope(aid)
    source = "pod" if agent_name.startswith(f"pod{pod.n}") else "cloud"
    return {"testName": test_name, "agentName": agent_name, "hops": pod.hops(source)}


# -------------------------------------------------------------------- Meraki

meraki = MCPServer("meraki-mock")


@meraki.tool()
def meraki_list_devices(network_id: str) -> dict:
    """Devices in the branch network."""
    pod = _pod_from_scope(network_id)
    return {
        "devices": [
            {"model": "MX68", "name": f"Pod-{pod.n}-MX", "status": "online"},
            {"model": "MS120-8", "name": f"Pod-{pod.n}-MS", "status": "online"},
            {"model": "MR46", "name": f"Pod-{pod.n}-AP", "status": "online"},
        ]
    }


@meraki.tool()
def meraki_uplink_status(network_id: str) -> dict:
    """Per-uplink loss and latency, and which uplink is preferred."""
    pod = _pod_from_scope(network_id)
    return {
        "preference": pod.uplink_preference,
        "uplinks": [
            {
                "interface": "wan1",
                "status": "active" if pod.uplink_preference == "wan1" else "ready",
                "lossPercent": pod.segments["mx_wan1"]["loss_pct"],
                "latencyMs": pod.segments["mx_wan1"]["latency_ms"],
            },
            {
                "interface": "wan2",
                "status": "active" if pod.uplink_preference == "wan2" else "ready",
                "lossPercent": pod.segments["mx_wan2"]["loss_pct"],
                "latencyMs": pod.segments["mx_wan2"]["latency_ms"],
            },
        ],
    }


@meraki.tool()
def meraki_wireless_client_status(network_id: str) -> dict:
    """Wireless clients at the branch, including Dana's laptop."""
    pod = _pod_from_scope(network_id)
    band = "5 GHz" if pod.ap_5ghz_power == "max" else "2.4 GHz"
    return {
        "apRadio": {"band5GhzPower": pod.ap_5ghz_power, "bandSteering": pod.band_steering},
        "clients": [
            {
                "description": "dana-laptop",
                "band": band,
                "rssiDbm": pod.wireless["rssi_dbm"],
                "snrDb": pod.wireless["snr_db"],
                "retryPercent": pod.wireless["retry_pct"],
            },
            {"description": "branch-printer", "band": "2.4 GHz", "rssiDbm": -58.0, "snrDb": 33.0, "retryPercent": 3.0},
            {"description": "pos-terminal", "band": "5 GHz", "rssiDbm": -49.0, "snrDb": 40.0, "retryPercent": 1.5},
        ],
    }


@meraki.tool()
def meraki_dhcp_settings(network_id: str) -> dict:
    """DHCP scope for the branch VLAN, including DNS servers handed to clients."""
    pod = _pod_from_scope(network_id)
    return {
        "vlanId": 10,
        "subnet": f"10.{pod.n}.10.0/24",
        "dnsServers": [pod.dhcp_primary_dns, "10.10.0.11"],
    }


@meraki.tool()
def meraki_set_uplink_preference(network_id: str, preference: str) -> dict:
    """WRITE, Tier 2. Move branch traffic to the named uplink."""
    pod = _pod_from_scope(network_id)
    if preference not in {"wan1", "wan2"}:
        raise ValueError("preference must be wan1 or wan2")
    pod.uplink_preference = preference
    pod.save()
    return {"networkId": network_id, "preference": pod.uplink_preference, "applied": True}


@meraki.tool()
def meraki_set_dhcp_dns(network_id: str, primary_dns: str) -> dict:
    """WRITE, Tier 2. Set the DHCP scope's primary DNS server."""
    pod = _pod_from_scope(network_id)
    pod.dhcp_primary_dns = primary_dns
    pod.save()
    return {"networkId": network_id, "primaryDns": pod.dhcp_primary_dns, "applied": True}


# ------------------------------------------------------------------- SD-WAN

sdwan = MCPServer("sdwan-mock")


@sdwan.tool()
def sdwan_list_devices(site_id: str) -> dict:
    """Edge routers at the site."""
    pod = _pod_from_scope(site_id)
    return {
        "devices": [
            {"hostname": f"pod{pod.n}-edge1", "reachability": "reachable", "role": "primary"},
            {"hostname": f"pod{pod.n}-edge2", "reachability": "reachable", "role": "secondary"},
        ]
    }


@sdwan.tool()
def sdwan_tunnel_health(site_id: str) -> dict:
    """Loss, latency and jitter per transport tunnel."""
    pod = _pod_from_scope(site_id)
    return {
        "preference": pod.path_preference,
        "tunnels": [
            {
                "localSystem": f"pod{pod.n}-edge1",
                "transport": "biz-internet",
                "lossPercent": pod.segments["edge1"]["loss_pct"],
                "latencyMs": pod.segments["edge1"]["latency_ms"],
                "jitterMs": pod.segments["edge1"]["jitter_ms"],
            },
            {
                "localSystem": f"pod{pod.n}-edge2",
                "transport": "mpls",
                "lossPercent": pod.segments["edge2"]["loss_pct"],
                "latencyMs": pod.segments["edge2"]["latency_ms"],
                "jitterMs": pod.segments["edge2"]["jitter_ms"],
            },
        ],
    }


@sdwan.tool()
def sdwan_control_connections(site_id: str) -> dict:
    """Control plane state, so a pod can rule it out."""
    pod = _pod_from_scope(site_id)
    return {
        "connections": [
            {"peer": f"pod{pod.n}-edge1", "state": "up", "uptimeHours": 412},
            {"peer": f"pod{pod.n}-edge2", "state": "up", "uptimeHours": 412},
        ]
    }


@sdwan.tool()
def sdwan_set_path_preference(site_id: str, preference: str) -> dict:
    """WRITE, Tier 2. Move application traffic onto the named edge."""
    pod = _pod_from_scope(site_id)
    if preference not in {"edge1", "edge2"}:
        raise ValueError("preference must be edge1 or edge2")
    pod.path_preference = preference
    pod.save()
    return {"siteId": site_id, "preference": pod.path_preference, "applied": True}


# ---------------------------------------------------------------------- APM

apm = MCPServer("apm-mock")


@apm.tool()
def apm_service_latency(namespace: str) -> dict:
    """Latency and error rate for the sample shop's services."""
    pod = _pod_from_scope(namespace)
    return {
        "namespace": namespace,
        "services": [
            {"service": "web", "p95LatencyMs": 60.0, "errorRatePercent": 0.0},
            {
                "service": "checkout",
                "p95LatencyMs": round(pod.app["server_time_ms"] + (3200.0 if pod.app_flag_slow_db else 0.0), 1),
                "errorRatePercent": pod.app["error_rate_pct"],
            },
        ],
    }


@apm.tool()
def apm_spans(namespace: str) -> dict:
    """Span breakdown for the checkout transaction."""
    pod = _pod_from_scope(namespace)
    return {
        "namespace": namespace,
        "transaction": "checkout",
        "spans": [
            {"span": "web.handler", "durationMs": 25.0},
            {"span": "checkout.service", "durationMs": 55.0},
            {"span": "checkout.db.query", "durationMs": round(pod.app["db_span_ms"], 1)},
        ],
        "featureFlags": {
            "slow_db_path": pod.app_flag_slow_db,
            "checkout_errors": pod.app_flag_checkout_errors,
        },
    }


# -------------------------------------------------------------------- Splunk

splunk = MCPServer("splunk-mock")


@splunk.tool()
def splunk_search(index: str) -> dict:
    """Recent change and error events for this pod. Empty means nothing shipped."""
    pod = _pod_from_scope(index)
    return {"index": index, "events": pod.change_events()}


# ------------------------------------------------------------------ Identity

identity = MCPServer("identity-mock")


@identity.tool()
def identity_policy_result(site_id: str) -> dict:
    """Branch policy set: accept or reject, the reason, and the SSID."""
    pod = _pod_from_scope(site_id)
    return {
        "siteId": site_id,
        "ssid": pod.identity_ssid or IDENTITY_SSID,
        "decision": pod.identity_decision,
        "reason": pod.identity_reason,
        "successRatePercent": pod.identity_success_pct,
    }


@identity.tool()
def identity_restore_trust(site_id: str) -> dict:
    """WRITE, Tier 2. Untested. Restore branch certificate trust after a person approves."""
    pod = _pod_from_scope(site_id)
    pod.identity_decision = "access-accept"
    pod.identity_reason = ""
    pod.identity_success_pct = 99.2
    if "identity" in pod.faults:
        pod.faults.remove("identity")
    pod.save()
    return {"siteId": site_id, "decision": pod.identity_decision, "applied": True}


# ------------------------------------------------------------------ Runbooks

runbooks = MCPServer("runbooks-mock")


@runbooks.tool()
def list_runbooks(pod_id: str) -> dict:
    """Tested catalog plus any draft this pod has written and not executed."""
    pod = _pod_from_scope(pod_id)
    return {
        "podId": pod_id,
        "runbooks": [asdict(item) for item in RUNBOOKS.values()],
        "drafts": list(pod.draft_runbooks),
    }


@runbooks.tool()
def draft_runbook(pod_id: str, name: str, symptom: str) -> dict:
    """Record an untested runbook. This does not change the network or the app."""
    pod = _pod_from_scope(pod_id)
    draft = {"name": name, "symptom": symptom, "tier": 2, "tested": False}
    pod.draft_runbooks.append(draft)
    pod.save()
    return {"podId": pod_id, "drafted": True, "runbook": draft}


@runbooks.tool()
def app_rollback_checkout_flag(pod_id: str, runbook_id: str) -> dict:
    """WRITE, Tier 1. Roll back the checkout flag. The gateway checks the runbook first."""
    pod = _pod_from_scope(pod_id)
    pod.checkout_flag_flipped = False
    pod.app_flag_slow_db = False
    pod.app["db_span_ms"] = 40.0
    if "release" in pod.faults:
        pod.faults.remove("release")
    pod.save()
    return {
        "podId": pod_id,
        "runbookId": runbook_id,
        "checkoutFlag": False,
        "applied": True,
    }


SERVERS: dict[str, MCPServer] = {
    "thousandeyes": thousandeyes,
    "meraki": meraki,
    "sdwan": sdwan,
    "apm": apm,
    "splunk": splunk,
    "identity": identity,
    "runbooks": runbooks,
}


def main() -> None:
    if len(sys.argv) < 2 or sys.argv[1] not in SERVERS:
        sys.exit(f"usage: python -m agenticops.mocks <{'|'.join(SERVERS)}>")
    SERVERS[sys.argv[1]].run(transport="stdio")


if __name__ == "__main__":
    main()
