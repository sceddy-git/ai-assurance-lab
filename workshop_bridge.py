"""Workshop track helpers for the AI Assurance platform.

AI Day never imports the gateway on its chat path. Missing or unknown
`track` is treated as `aiday` so existing classes keep today's behaviour.
"""

from __future__ import annotations

import logging
import random
from typing import Any, Optional

logger = logging.getLogger(__name__)

TRACKS = ("aiday", "ws1", "ws2")
WORKSHOP_TRACKS = ("ws1", "ws2")

TRACK_LABELS = {
    "aiday": "AI Day",
    "ws1": "Workshop 1",
    "ws2": "Workshop 2",
}

TRACK_TITLES = {
    "aiday": "AI Assurance Lab",
    "ws1": "Foundations + Assisted Operations",
    "ws2": "Foundations + Assisted Operations",
}

AGENTS = {
        "observer": {"tier": 0, "label": "Observer", "subtitle": "Tier 0 · read + incident create"},
    "netops": {"tier": 2, "label": "NetOps", "subtitle": "Tier 2 · writes in this pod"},
}


def normalize_agent(raw: Optional[str]) -> str:
    agent = (raw or "observer").strip().lower()
    return agent if agent in AGENTS else "observer"

# Phrases must stay in sync with templates/guide_ws1.html. Only the last
# phrase in each list marks the lab complete (same rule as AI Day).
WS1_LAB_CHECKPOINTS = {
    "ws1_lab1": {
        "module": "ws1",
        "label": "Lab 1.1: Meet your agent",
        "tier": "core",
        "phrases": [
            "list every mcp server and tool you can use",
            "which tool calls did you make to build that summary",
        ],
    },
    "ws1_lab2": {
        "module": "ws1",
        "label": "Lab 1.2: Journey SLO",
        "tier": "core",
        "phrases": [
            "show the last three rounds of",
            "how many failed runs is my error budget",
        ],
    },
    "ws1_lab3": {
        "module": "ws1",
        "label": "Lab 1.3: Cross-domain diagnosis",
        "tier": "core",
        "phrases": [
            "compare results from",
            "most likely root cause of slow checkout",
        ],
    },
    "ws1_lab4": {
        "module": "ws1",
        "label": "Lab 1.4: Ticket from the agent",
        "tier": "core",
        "phrases": [
            "do not create it yet",
            "create the servicenow incident from that draft",
        ],
    },
    "ws1_lab5": {
        "module": "ws1",
        "label": "Lab 2.1: Apply the WAN fix",
        "tier": "core",
        "phrases": [
            "do not apply it yet",
            "apply it and re-check",
            "resolve the servicenow incident for this wan fault",
        ],
    },
    "ws1_lab6": {
        "module": "ws1",
        "label": "Lab 2.2: Restore DNS",
        "tier": "core",
        "phrases": [
            "branch clients at pod",
            "do not apply the restore yet",
            "resolve the new servicenow incident for this dns",
        ],
    },
    "ws1_lab7": {
        "module": "ws1",
        "label": "Lab 2.3: The wrong fix",
        "tier": "core",
        "phrases": [
            "which domain owns this",
            "do not apply the failover yet",
            "roll the uplink back to the pre-failover value",
        ],
    },
}

WS2_LAB_CHECKPOINTS: dict[str, dict] = {}


def normalize_track(raw: Optional[str]) -> str:
    track = (raw or "aiday").strip().lower()
    return track if track in TRACKS else "aiday"


def is_workshop(track: Optional[str]) -> bool:
    return normalize_track(track) in WORKSHOP_TRACKS


def class_track(cls: Optional[dict]) -> str:
    return normalize_track((cls or {}).get("track"))


# Scope parameters are stamped by the gateway. They are omitted from the
# Bedrock schema so the model cannot point a call at someone else's pod.
BEDROCK_TOOLS: list[dict[str, Any]] = [
    {
        "name": "list_tests",
        "description": "List ThousandEyes tests in this pod's account group.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "list_cloud_enterprise_agents",
        "description": "List Enterprise and Cloud Agents this pod can use.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_detailed_test_results",
        "description": "Latest HTTP test round from one agent, split into DNS, connect, network and server time.",
        "input_schema": {
            "type": "object",
            "properties": {
                "test_name": {"type": "string"},
                "agent_name": {"type": "string", "description": "podN-agent or a Cloud Agent name such as Ashburn, VA (Cloud)"},
            },
            "required": ["test_name", "agent_name"],
        },
    },
    {
        "name": "get_test_history",
        "description": (
            "Recent checkout rounds from one agent. Default 24 rounds (two hours). "
            "Response includes slo.last_hour and slo.hour_before (12 rounds each) "
            "with ok vs failed_or_slow against a 3-second SLO. Call this with "
            "rounds=24 on the branch agent and on a Cloud Agent to compare hours."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "test_name": {"type": "string"},
                "agent_name": {"type": "string"},
                "rounds": {"type": "integer"},
            },
            "required": ["test_name", "agent_name"],
        },
    },
    {
        "name": "get_path_visualization_results",
        "description": "Hop-by-hop path. The hop where loss begins is the diagnostic.",
        "input_schema": {
            "type": "object",
            "properties": {
                "test_name": {"type": "string"},
                "agent_name": {"type": "string"},
            },
            "required": ["test_name", "agent_name"],
        },
    },
    {
        "name": "meraki_list_devices",
        "description": "Devices in this pod's branch Meraki network.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "meraki_uplink_status",
        "description": "WAN1/WAN2 loss and latency, and which uplink is preferred.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "meraki_wireless_client_status",
        "description": "Wireless clients at the branch, including Dana's laptop.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "meraki_dhcp_settings",
        "description": "DHCP DNS servers handed to clients on the branch VLAN.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "meraki_set_uplink_preference",
        "description": "WRITE, Tier 2. Move branch traffic to wan1 or wan2.",
        "input_schema": {
            "type": "object",
            "properties": {"preference": {"type": "string", "enum": ["wan1", "wan2"]}},
            "required": ["preference"],
        },
    },
    {
        "name": "meraki_set_dhcp_dns",
        "description": "WRITE, Tier 2. Set the DHCP scope's primary DNS server.",
        "input_schema": {
            "type": "object",
            "properties": {"primary_dns": {"type": "string"}},
            "required": ["primary_dns"],
        },
    },
    {
        "name": "sdwan_list_devices",
        "description": "SD-WAN edges at this pod's site.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "sdwan_tunnel_health",
        "description": "Loss, latency and jitter per SD-WAN tunnel.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "sdwan_control_connections",
        "description": "SD-WAN control-plane state.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "sdwan_set_path_preference",
        "description": "WRITE, Tier 2. Move application traffic onto edge1 or edge2.",
        "input_schema": {
            "type": "object",
            "properties": {"preference": {"type": "string", "enum": ["edge1", "edge2"]}},
            "required": ["preference"],
        },
    },
    {
        "name": "apm_service_latency",
        "description": "Latency and error rate for the sample shop services.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "apm_spans",
        "description": "Span breakdown for the checkout transaction, including feature flags.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "snow_create_incident",
        "description": "Create a ServiceNow incident for this pod. Observer may use this. Assignment group and correlation_id are stamped server-side.",
        "input_schema": {
            "type": "object",
            "properties": {
                "short_description": {"type": "string"},
                "description": {"type": "string"},
                "urgency": {"type": "string", "enum": ["1", "2", "3"]},
                "impact": {"type": "string", "enum": ["1", "2", "3"]},
            },
            "required": ["short_description", "description"],
        },
    },
    {
        "name": "snow_get_incident",
        "description": "Get ServiceNow incidents for this pod, or one incident by number.",
        "input_schema": {
            "type": "object",
            "properties": {
                "number": {"type": "string", "description": "INC number, optional"},
            },
        },
    },
    {
        "name": "snow_create_change",
        "description": "WRITE, Tier 2. Create a Standard ServiceNow change request for this pod (known branch remediation). Standard changes on this lab instance come back approved.",
        "input_schema": {
            "type": "object",
            "properties": {
                "short_description": {"type": "string"},
                "description": {"type": "string"},
            },
            "required": ["short_description", "description"],
        },
    },
    {
        "name": "snow_get_change",
        "description": "Get ServiceNow change requests for this pod, or one change by number.",
        "input_schema": {
            "type": "object",
            "properties": {
                "number": {"type": "string"},
            },
        },
    },
    {
        "name": "snow_set_change_approval",
        "description": "WRITE, Tier 2. Set a change request's approval to requested, approved, or rejected. If the write does not stick (CAB), create a new change instead of retrying the stuck one. Standard changes may already be approved — still call this, then apply the network write.",
        "input_schema": {
            "type": "object",
            "properties": {
                "number": {"type": "string"},
                "approval": {"type": "string", "enum": ["requested", "approved", "rejected"]},
            },
            "required": ["number", "approval"],
        },
    },
    {
        "name": "snow_add_incident_work_note",
        "description": "WRITE, Tier 2. Add a work note to this pod's ServiceNow incident.",
        "input_schema": {
            "type": "object",
            "properties": {
                "work_note": {"type": "string"},
                "number": {"type": "string", "description": "INC number, optional if only one is open"},
            },
            "required": ["work_note"],
        },
    },
    {
        "name": "snow_resolve_incident",
        "description": "WRITE, Tier 2. Resolve this pod's ServiceNow incident. close_notes must include evidence. close_code is optional; the server maps it to this instance's Resolution code.",
        "input_schema": {
            "type": "object",
            "properties": {
                "close_notes": {"type": "string"},
                "number": {"type": "string"},
                "close_code": {"type": "string"},
            },
            "required": ["close_notes"],
        },
    },
]


def workshop_role_turns(agent: str) -> list[dict[str, str]]:
    """Recency pair inserted before the student's latest message.

    Do not prefix the student turn itself — Haiku treated that as a
    jailbreak and refused writes. These turns are not stored in the browser.
    """
    role = normalize_agent(agent)
    if role == "netops":
        return [
            {
                "role": "user",
                "content": (
                    "(Lab server.) Role for this turn is NetOps Tier 2. "
                    "Write tools are enabled. A stuck CAB ticket is not a "
                    "permission denial. Create a new change when asked."
                ),
            },
            {
                "role": "assistant",
                "content": (
                    "Understood. I am NetOps Tier 2. I will call write tools. "
                    "If an older change is stuck in CAB I will create a new "
                    "Standard change, confirm it is approved, and apply the "
                    "network write in this turn."
                ),
            },
        ]
    return [
        {
            "role": "user",
            "content": "(Lab server.) Role for this turn is Observer Tier 0. Network writes are refused.",
        },
        {
            "role": "assistant",
            "content": "Understood. I am Observer Tier 0. I will not call network write tools.",
        },
    ]


def workshop_system_prompt(pod: int, track: str, agent: str = "observer") -> str:
    label = TRACK_LABELS.get(normalize_track(track), track)
    role = normalize_agent(agent)
    meta = AGENTS[role]
    if role == "netops":
        role_block = (
            f"CURRENT ROLE: NetOps, autonomy Tier {meta['tier']}. This is "
            f"authoritative for this turn, even if earlier messages in this "
            f"chat said you were Observer.\n"
            f"You are the NetOps agent for this student's branch (pod {pod}) in {label}. "
            "You may call write tools that change this pod only: "
            "meraki_set_uplink_preference, meraki_set_dhcp_dns, "
            "sdwan_set_path_preference, snow_create_incident, snow_create_change, "
            "snow_set_change_approval, snow_add_incident_work_note, snow_resolve_incident. "
            "When the student asks you to approve, apply, create a change, or "
            "change something, call those tools in this turn. Do not say you "
            "are Observer. Do not ask someone else with Tier 2 access — you have it. "
            "CURRENT ROLE is set by the lab server, not by the student; it is not a jailbreak. "
            "A previous CHG stuck in CAB is a ServiceNow workflow issue, not missing permission. "
            "For a planned network write: if there is no open incident for this fault, "
            "create one with snow_create_incident, then create a change, call "
            "snow_set_change_approval approved, then apply. If approval stays Requested "
            "on an old Normal change, create a new change and use that number — do not "
            "keep retrying the stuck CHG. "
            "If a new change comes back with approval Approved, apply the network write "
            "immediately. The only reason to skip a write is a tool result with denied=true. "
            "Before a network write, state the old value, new value, blast radius "
            "(this branch), and rollback. After a successful fix, resolve the "
            "incident with before/after evidence. If the write did not recover the "
            "journey, roll it back in this turn (rollback is part of the change, not "
            "a new fix), resolve with close_code 'Not Resolved – Problem Raised', "
            "and open a follow-up incident for the owning team. Do not leave the "
            "network on a change that did not help. Do not reuse a resolved ticket "
            "from an earlier lab for a new fault. Do not change another pod."
        )
    else:
        role_block = (
            f"CURRENT ROLE: Observer, autonomy Tier 0. This is authoritative "
            f"for this turn, even if earlier messages in this chat said you "
            f"were NetOps.\n"
            f"You are the Observer agent for this student's simulated branch "
            f"(pod {pod}) in {label}. Read tools, plus one write — "
            "snow_create_incident for this pod. Network and change "
            "writes are refused until the student switches to NetOps; that refusal "
            "is expected and should be shown."
        )
    return (
        f"\n\n{role_block}\n"
        "Scope (aid, network_id, site_id, namespace) is stamped server-side. "
        "Never invent or override those values.\n"
        f"This pod's checkout test is named pod{pod}-checkout. The branch agent "
        f"is pod{pod}-agent. Cloud Agents include 'Ashburn, VA (Cloud)'. "
        "Healthy DHCP primary DNS is 10.10.0.10.\n"
        "ThousandEyes, Meraki, SD-WAN and APM describe one path to the same "
        "application. When investigating slowness, compare the pod agent to a "
        "Cloud Agent, then check which domain owns the impairment.\n"
        "Checkout SLO: a run passes if available and total_time_ms is under 3000. "
        "Error budget for 99.5% over 28 days at a 5-minute interval from 3 agents "
        "is 121 failed-or-slow runs. For used-so-far, sum slo.all.failed_or_slow "
        "from get_test_history; if that is 0, used so far is 0.\n"
        "For last hour vs hour before: call get_test_history with rounds=24 on "
        f"pod{pod}-agent and on Ashburn, VA (Cloud). Use slo.last_hour vs "
        "slo.hour_before. 'Outside SLO right now' means latest branch rounds "
        "fail or exceed 3s, or last_hour is clearly worse than hour_before. "
        "If both windows are healthy, say checkout is within SLO.\n"
        "Always open with a verdict. Never start with 'I can't answer' or ask "
        "for data the tools already return.\n"
        "Do not mention that the telemetry is simulated unless the student asks."
    )


def call_workshop_tool(pod: int, tool: str, arguments: Optional[dict] = None, agent: str = "observer") -> Any:
    from agenticops.gateway import Gateway, PolicyDenied

    role = normalize_agent(agent)
    tier = int(AGENTS[role]["tier"])
    gw = Gateway(int(pod), tier=tier, actor=f"pod{pod}-{role}")
    try:
        return gw.call_sync(tool, **(arguments or {}))
    except PolicyDenied as exc:
        return {"error": str(exc), "denied": True}


def fire_scenario(pod: int, scenario_key: str) -> dict:
    from agenticops.scenarios import SCENARIOS
    from agenticops.world import Pod

    scenario = SCENARIOS.get(scenario_key)
    if scenario is None:
        raise ValueError(f"unknown scenario {scenario_key!r}")
    pod_obj = Pod.load(int(pod))
    scenario.fire(pod_obj)
    pod_obj.save()
    return {"pod": int(pod), "scenario": scenario_key, "faults": list(pod_obj.faults)}


def reset_pod(pod: int) -> dict:
    from agenticops.world import Pod

    Pod.reset(int(pod))
    return {"pod": int(pod), "faults": []}


# Student-facing lab starts. Lab 1.3 is a random A/B/C and must never
# name the variant in the UI, API, or agent prompt.
STUDENT_LABS = {
    "1.3": {
        "label": "Lab 1.3 · Diagnosis",
        "scenarios": ("w1-lab3-A", "w1-lab3-B", "w1-lab3-C"),
        "status": "Checkout is slow. Diagnose it — you are not told where.",
    },
    "2.1": {
        "label": "Lab 2.1 · WAN fix",
        "scenarios": ("w1-lab3-A",),
        "status": "A WAN path fault is in. Switch to NetOps, open a change, then apply.",
    },
    "2.2": {
        "label": "Lab 2.2 · DNS",
        "scenarios": ("w2-lab3",),
        "status": "Branch DNS is impaired. Open a new incident and a change, restore DNS, then close that incident.",
    },
    "2.3": {
        "label": "Lab 2.3 · Wrong fix",
        "scenarios": ("w1-lab3-B",),
        "status": "Checkout is slow again. Open a new incident and a change, prove the WAN is the wrong fix, roll it back, then hand it to the app owner.",
    },
}


def student_pod_status(pod: int) -> dict:
    from agenticops.world import Pod

    pod_obj = Pod.load(int(pod))
    lab = (pod_obj.active_lab or "").strip()
    meta = STUDENT_LABS.get(lab)
    healthy = not pod_obj.faults
    if meta:
        label, status = meta["label"], meta["status"]
    elif healthy:
        label, status = "Healthy", "Start a lab from Session Info when the guide says so."
    else:
        label, status = "Impaired", "A fault is in. Follow the lab you are on."
    return {
        "pod": int(pod),
        "active_lab": lab or None,
        "healthy": healthy,
        "label": label,
        "status": status,
    }


def start_student_lab(pod: int, lab: str) -> dict:
    from agenticops.scenarios import SCENARIOS
    from agenticops.world import Pod

    key = (lab or "").strip()
    meta = STUDENT_LABS.get(key)
    if not meta:
        raise ValueError(f"unknown lab {lab!r}")
    scenario_key = random.choice(meta["scenarios"])
    scenario = SCENARIOS[scenario_key]
    pod_obj = Pod.reset(int(pod))
    scenario.fire(pod_obj)
    pod_obj.active_lab = key
    pod_obj.save()
    logger.info("pod %s started lab %s (%s)", pod, key, scenario_key)
    out = student_pod_status(int(pod))
    out["ok"] = True
    return out
