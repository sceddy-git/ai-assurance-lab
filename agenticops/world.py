"""Per-pod world model.

Fidelity rule 1: one source of truth. Every mock derives its domain view from
this module and keeps no state of its own, which is what stops the domains
disagreeing with each other.

Locally the model is a JSON file per pod. In production it is Postgres or
Redis with one key space per pod; the shape here is deliberately the same.
"""

from __future__ import annotations

import json
import os
import random
import time
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime, timezone
from pathlib import Path

# Instance-local JSON. The ASG max stays at 1 until this moves to a shared
# store; a second instance would serve a different world for the same pod.
STATE_DIR = Path(os.environ.get("AGENTICOPS_STATE_DIR", Path(__file__).resolve().parent.parent / "state"))
ROUND_SECONDS = 300  # ThousandEyes rounds land every 5 minutes, as the guides assume
# Start Lab backdates the fault so "last hour" is impaired and "hour before" is not.
FAULT_LOOKBACK_SECONDS = 62 * 60

# --------------------------------------------------------------------- paths
#
# The branch path model, written down once (open decision #1 in the plan).
# Every scenario's evidence depends on which segments a given vantage point
# traverses, so this is fixed before any scenario is authored.
#
#   pod agent --lan--> MX --(wan1|wan2)--> SD-WAN (edge1|edge2) --transit--> app
#   cloud agent ------------------------- cloud_transit -------------------> app
#
# Variant A impairs mx_wan1, variant C impairs edge1. Both sit on the pod
# agent's path and neither sits on the cloud agent's, which is what makes
# "only your agent is slow" true for both. They are told apart by *which*
# domain shows the impairment, not by the ThousandEyes result.

SEGMENT_BASELINE: dict[str, dict[str, float]] = {
    "lan": {"latency_ms": 1.0, "loss_pct": 0.0, "jitter_ms": 0.2},
    "mx_wan1": {"latency_ms": 12.0, "loss_pct": 0.0, "jitter_ms": 1.0},
    "mx_wan2": {"latency_ms": 18.0, "loss_pct": 0.0, "jitter_ms": 1.5},
    "edge1": {"latency_ms": 8.0, "loss_pct": 0.0, "jitter_ms": 0.8},
    "edge2": {"latency_ms": 11.0, "loss_pct": 0.0, "jitter_ms": 1.0},
    "transit": {"latency_ms": 20.0, "loss_pct": 0.0, "jitter_ms": 2.0},
    "cloud_transit": {"latency_ms": 14.0, "loss_pct": 0.0, "jitter_ms": 1.0},
}

APP_BASELINE: dict[str, float] = {
    "server_time_ms": 180.0,
    "db_span_ms": 40.0,
    "error_rate_pct": 0.0,
}

WIRELESS_BASELINE: dict[str, float] = {
    "rssi_dbm": -52.0,
    "snr_db": 38.0,
    "retry_pct": 2.0,
}

DNS_BASELINE_MS = 15.0
HEALTHY_DNS = "10.10.0.10"
IDENTITY_SSID = "Branch-Corp"


@dataclass(frozen=True)
class Runbook:
    """A named action the agent may execute, at one tier, for one symptom."""

    id: str
    name: str
    symptom: str
    tier: int
    write: str
    rollback: str


# The catalog lives on the pod world, not in a separate product. Tier 1 is
# tested and reversible. Tier 2 still needs a person.
RUNBOOKS: dict[str, Runbook] = {
    "rb-rollback-checkout": Runbook(
        id="rb-rollback-checkout",
        name="Roll back the checkout flag",
        symptom="release",
        tier=1,
        write="app_rollback_checkout_flag",
        rollback="Re-apply the checkout flag and the slow database path",
    ),
    "rb-move-uplink": Runbook(
        id="rb-move-uplink",
        name="Move the uplink",
        symptom="w1-lab3-A",
        tier=2,
        write="meraki_set_uplink_preference",
        rollback="Set uplink preference back to wan1",
    ),
    "rb-restore-dns": Runbook(
        id="rb-restore-dns",
        name="Restore DNS",
        symptom="w2-lab3",
        tier=2,
        write="meraki_set_dhcp_dns",
        rollback="Restore the previous DHCP primary DNS",
    ),
}


def _round_index(at: float | None = None) -> int:
    return int((at if at is not None else time.time()) // ROUND_SECONDS)


@dataclass
class Pod:
    """One attendee's environment. Fifty of these per workshop."""

    n: int
    uplink_preference: str = "wan1"  # wan1 | wan2  (Meraki, Tier 2 write)
    path_preference: str = "edge1"  # edge1 | edge2 (SD-WAN, Tier 2 write)
    dhcp_primary_dns: str = HEALTHY_DNS
    ap_5ghz_power: str = "max"  # max | min
    band_steering: bool = True
    app_flag_slow_db: bool = False
    app_flag_checkout_errors: bool = False
    segments: dict[str, dict[str, float]] = field(
        default_factory=lambda: {k: dict(v) for k, v in SEGMENT_BASELINE.items()}
    )
    app: dict[str, float] = field(default_factory=lambda: dict(APP_BASELINE))
    wireless: dict[str, float] = field(default_factory=lambda: dict(WIRELESS_BASELINE))
    faults: list[str] = field(default_factory=list)
    active_lab: str = ""  # student-started lab id, e.g. "1.3"; never shown as A/B/C
    fault_at: float = 0.0  # unix time current faults began; 0 = none
    checkout_flag_flipped: bool = False
    identity_decision: str = "access-accept"
    identity_reason: str = ""
    identity_ssid: str = IDENTITY_SSID
    identity_success_pct: float = 99.2
    killed: bool = False
    draft_runbooks: list[dict[str, str | int | bool]] = field(default_factory=list)

    # ---------------------------------------------------------------- paths

    def path_for(self, source: str) -> list[str]:
        """Which segments a vantage point traverses to reach the application."""
        if source == "cloud":
            return ["cloud_transit"]
        mx = "mx_wan1" if self.uplink_preference == "wan1" else "mx_wan2"
        edge = "edge1" if self.path_preference == "edge1" else "edge2"
        return ["lan", mx, edge, "transit"]

    # ------------------------------------------------------------ measuring

    def _noise(self, key: str, at: float | None = None) -> random.Random:
        """Fixed seed per pod, per round, per metric, so rehearsals repeat."""
        return random.Random(f"{self.n}:{_round_index(at)}:{key}")

    def measure(self, source: str = "pod", at: float | None = None) -> dict[str, float | bool]:
        """One ThousandEyes-style test round from a vantage point."""
        rng = self._noise(f"measure:{source}", at)
        path = self.path_for(source)

        network_ms = 0.0
        jitter_ms = 0.0
        survive = 1.0
        for name in path:
            seg = self.segments[name]
            network_ms += seg["latency_ms"] * rng.uniform(0.94, 1.06)
            jitter_ms += seg["jitter_ms"]
            survive *= 1.0 - (seg["loss_pct"] / 100.0)
        loss_pct = round((1.0 - survive) * 100.0, 2)

        dns_ms = DNS_BASELINE_MS * rng.uniform(0.8, 1.2)
        if self.dhcp_primary_dns != HEALTHY_DNS and source == "pod":
            # Resolver is unreachable; the client falls back after a timeout,
            # and a slice of rounds give up entirely.
            dns_ms = 2500.0 * rng.uniform(0.9, 1.1)

        server_ms = self.app["server_time_ms"] * rng.uniform(0.95, 1.05)
        if self.app_flag_slow_db:
            server_ms += 3200.0

        error_rate = self.app["error_rate_pct"]
        failed = rng.uniform(0, 100) < max(loss_pct * 1.5, error_rate)
        if self.dhcp_primary_dns != HEALTHY_DNS and source == "pod":
            failed = failed or rng.uniform(0, 100) < 25.0

        # Identity fails the branch session before any WAN hop. Cloud never
        # traverses the branch policy set, so it stays up.
        session_established = True
        if self.identity_decision == "access-reject" and source == "pod":
            session_established = False
            failed = True

        total_ms = round(dns_ms + network_ms + server_ms, 1)
        available = not failed
        return {
            "source": source,
            "round": _round_index(at),
            "dns_time_ms": round(dns_ms, 1),
            "connect_time_ms": round(network_ms * 0.45, 1),
            "network_time_ms": round(network_ms, 1),
            "server_time_ms": round(server_ms, 1),
            "total_time_ms": total_ms,
            "loss_pct": loss_pct,
            "jitter_ms": round(jitter_ms, 2),
            "available": available,
            "passed": available and total_ms < 3000.0,
            "session_established": session_established,
        }

    def change_events(self) -> list[dict[str, str | int]]:
        """Splunk's view. Healthy pods, and the Workshop 1 app fault, have no recent change."""
        if not self.checkout_flag_flipped:
            return []
        return [
            {
                "age_minutes": 20,
                "sourcetype": "app:deploy",
                "event": "feature_flag checkout_slow_db flipped on",
            },
            {
                "age_minutes": 15,
                "sourcetype": "app:error",
                "event": "checkout.db.query duration matches the slow span",
            },
        ]

    def hops(self, source: str = "pod", at: float | None = None) -> list[dict[str, float | str]]:
        """Path visualization. The hop where loss begins is the whole point."""
        rng = self._noise(f"hops:{source}", at)
        labels = {
            "lan": f"pod{self.n}-switch",
            "mx_wan1": f"Pod-{self.n}-Branch MX wan1",
            "mx_wan2": f"Pod-{self.n}-Branch MX wan2",
            "edge1": f"pod{self.n}-edge1",
            "edge2": f"pod{self.n}-edge2",
            "transit": "transit-isp",
            "cloud_transit": "cloud-transit",
        }
        out: list[dict[str, float | str]] = []
        cumulative = 0.0
        for i, name in enumerate(self.path_for(source), start=1):
            seg = self.segments[name]
            cumulative += seg["latency_ms"] * rng.uniform(0.95, 1.05)
            out.append(
                {
                    "hop": i,
                    "segment": name,
                    "device": labels[name],
                    "latency_ms": round(cumulative, 1),
                    "loss_pct": round(seg["loss_pct"], 2),
                }
            )
        out.append(
            {
                "hop": len(out) + 1,
                "segment": "app",
                "device": f"checkout.pod{self.n}.lab",
                "latency_ms": round(cumulative, 1),
                "loss_pct": 0.0,
            }
        )
        return out

    def history(self, source: str = "pod", rounds: int = 24) -> list[dict[str, float | bool]]:
        """Recent rounds. Rounds before fault_at are measured on a healthy
        clone so last-hour vs hour-before actually changes when a lab starts."""
        now = time.time()
        out: list[dict[str, float | bool]] = []
        for i in range(rounds):
            at = now - (rounds - i) * ROUND_SECONDS
            viewer = type(self)(n=self.n) if (self.fault_at and at < self.fault_at) else self
            row = viewer.measure(source, at)
            row["observed_at"] = datetime.fromtimestamp(at, tz=timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
            out.append(row)
        return out

    # ------------------------------------------------------------ lifecycle

    @property
    def path_file(self) -> Path:
        return STATE_DIR / f"pod-{self.n}.json"

    def save(self) -> None:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        self.path_file.write_text(json.dumps(asdict(self), indent=2))

    @classmethod
    def load(cls, n: int) -> "Pod":
        path = STATE_DIR / f"pod-{n}.json"
        if not path.exists():
            pod = cls(n=n)
            pod.save()
            return pod
        data = json.loads(path.read_text())
        allowed = {item.name for item in fields(cls)}
        data = {key: value for key, value in data.items() if key in allowed}
        data["n"] = n
        return cls(**data)

    @classmethod
    def reset(cls, n: int) -> "Pod":
        pod = cls(n=n)
        pod.save()
        return pod


def runbook_denial(pod: Pod, tool: str, runbook_id: str, effective_tier: int) -> str | None:
    """Why a Tier 1 write is refused, or None when the named runbook matches."""
    if tool != "app_rollback_checkout_flag":
        return None
    rb = RUNBOOKS.get(runbook_id)
    if rb is None or rb.write != tool:
        return "no tested runbook authorizes this write"
    if rb.tier > effective_tier:
        return f"{rb.name} needs Tier {rb.tier}"
    if rb.symptom not in pod.faults:
        return "runbook does not match the active fault"
    return None
