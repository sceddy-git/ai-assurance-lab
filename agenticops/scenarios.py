"""Scenario catalog.

Each scenario names a state change, and the proctor guide's "what the evidence
shows" column is its acceptance test (see ops.py check).

Fixes are modelled, not just faults: an approved Tier 2 change moves the world
model onto a clean path and the next round recovers. A wrong fix changes
nothing, which is the point of Lab 2.4 stage 2.
"""

from __future__ import annotations

import time
from collections.abc import Callable

from .world import FAULT_LOOKBACK_SECONDS, HEALTHY_DNS, Pod

Mutator = Callable[[Pod], None]


def _apply_a(pod: Pod) -> None:
    pod.segments["mx_wan1"]["loss_pct"] = 8.0
    # Extra delay is large enough that branch checkout misses the 3s SLO.
    pod.segments["mx_wan1"]["latency_ms"] = 12.0 + 3200.0


def _clear_a(pod: Pod) -> None:
    pod.segments["mx_wan1"]["loss_pct"] = 0.0
    pod.segments["mx_wan1"]["latency_ms"] = 12.0


def _apply_b(pod: Pod) -> None:
    pod.app_flag_slow_db = True
    pod.app["db_span_ms"] = 40.0 + 3200.0


def _clear_b(pod: Pod) -> None:
    pod.app_flag_slow_db = False
    pod.app["db_span_ms"] = 40.0


def _apply_c(pod: Pod) -> None:
    pod.segments["edge1"]["loss_pct"] = 10.0
    pod.segments["edge1"]["latency_ms"] = 8.0 + 3200.0


def _clear_c(pod: Pod) -> None:
    pod.segments["edge1"]["loss_pct"] = 0.0
    pod.segments["edge1"]["latency_ms"] = 8.0


def _apply_w2_lab1(pod: Pod) -> None:
    pod.ap_5ghz_power = "min"
    pod.band_steering = False
    pod.wireless.update({"rssi_dbm": -78.0, "snr_db": 11.0, "retry_pct": 34.0})


def _clear_w2_lab1(pod: Pod) -> None:
    pod.ap_5ghz_power = "max"
    pod.band_steering = True
    pod.wireless.update({"rssi_dbm": -52.0, "snr_db": 38.0, "retry_pct": 2.0})


def _apply_w2_lab3(pod: Pod) -> None:
    pod.dhcp_primary_dns = "10.99.99.99"


def _clear_w2_lab3(pod: Pod) -> None:
    pod.dhcp_primary_dns = HEALTHY_DNS


def _apply_w2_lab4_s2(pod: Pod) -> None:
    pod.app_flag_checkout_errors = True
    pod.app["error_rate_pct"] = 20.0


def _clear_w2_lab4_s2(pod: Pod) -> None:
    pod.app_flag_checkout_errors = False
    pod.app["error_rate_pct"] = 0.0


def _apply_release(pod: Pod) -> None:
    pod.checkout_flag_flipped = True
    pod.app_flag_slow_db = True
    pod.app["db_span_ms"] = 40.0 + 3200.0


def _clear_release(pod: Pod) -> None:
    pod.checkout_flag_flipped = False
    pod.app_flag_slow_db = False
    pod.app["db_span_ms"] = 40.0


def _apply_identity(pod: Pod) -> None:
    pod.identity_decision = "access-reject"
    pod.identity_reason = "certificate mismatch"
    pod.identity_success_pct = 0.0


def _clear_identity(pod: Pod) -> None:
    pod.identity_decision = "access-accept"
    pod.identity_reason = ""
    pod.identity_success_pct = 99.2


class Scenario:
    def __init__(
        self,
        key: str,
        summary: str,
        apply: Mutator,
        clear: Mutator,
        resolved_by: Callable[[Pod], bool],
        fix_hint: str,
    ) -> None:
        self.key = key
        self.summary = summary
        self._apply = apply
        self._clear = clear
        self.resolved_by = resolved_by
        self.fix_hint = fix_hint

    def fire(self, pod: Pod) -> None:
        self._apply(pod)
        if self.key not in pod.faults:
            pod.faults.append(self.key)
        pod.fault_at = time.time() - FAULT_LOOKBACK_SECONDS

    def clear(self, pod: Pod) -> None:
        self._clear(pod)
        if self.key in pod.faults:
            pod.faults.remove(self.key)
        if not pod.faults:
            pod.fault_at = 0.0


SCENARIOS: dict[str, Scenario] = {
    "w1-lab3-A": Scenario(
        "w1-lab3-A",
        "MX WAN1 at 8% loss and +120 ms",
        _apply_a,
        _clear_a,
        # Moving the uplink preference to WAN2 takes mx_wan1 off the path.
        lambda pod: pod.uplink_preference == "wan2",
        "Meraki: set uplink preference to wan2",
    ),
    "w1-lab3-B": Scenario(
        "w1-lab3-B",
        "Feature flag adds 2 s to the checkout database call",
        _apply_b,
        _clear_b,
        # No network change helps. Only the flag going off resolves it.
        lambda pod: not pod.app_flag_slow_db,
        "Application owner: turn the flag off (no network fix works)",
    ),
    "w1-lab3-C": Scenario(
        "w1-lab3-C",
        "edge1 internet interface at 10% loss",
        _apply_c,
        _clear_c,
        lambda pod: pod.path_preference == "edge2",
        "SD-WAN: set path preference to edge2",
    ),
    "w2-lab1": Scenario(
        "w2-lab1",
        "AP 5 GHz power at minimum, band steering off",
        _apply_w2_lab1,
        _clear_w2_lab1,
        lambda pod: pod.ap_5ghz_power == "max" and pod.band_steering,
        "Network Ops does not fix this in the lab; L1 escalates with evidence",
    ),
    "w2-lab3": Scenario(
        "w2-lab3",
        "DHCP primary DNS set to an unreachable server",
        _apply_w2_lab3,
        _clear_w2_lab3,
        lambda pod: pod.dhcp_primary_dns == HEALTHY_DNS,
        "Meraki: restore the DHCP primary DNS (Tier 2, self-approved)",
    ),
    "w2-lab4-stage2": Scenario(
        "w2-lab4-stage2",
        "Feature flag makes checkout error on 20% of orders",
        _apply_w2_lab4_s2,
        _clear_w2_lab4_s2,
        # Deliberately not resolvable by failing back. Only the app owner's
        # flag change fixes it.
        lambda pod: not pod.app_flag_checkout_errors,
        "Application owner runs flag off; failing back the WAN changes nothing",
    ),
    "release": Scenario(
        "release",
        "Checkout flag flipped in the last hour; the database call is slow",
        _apply_release,
        _clear_release,
        lambda pod: not pod.checkout_flag_flipped and not pod.app_flag_slow_db,
        "Tier 1 runbook: roll back the checkout flag",
    ),
    "identity": Scenario(
        "identity",
        "Branch policy set rejects the certificate",
        _apply_identity,
        _clear_identity,
        lambda pod: pod.identity_decision == "access-accept",
        "No tested runbook. Tier 2 restores trust after a person approves",
    ),
}
