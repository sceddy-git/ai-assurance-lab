"""Offline checks for the workshop gateway and the ServiceNow adapter.

No Bedrock and no live ServiceNow. Run before deploy:

    python3 -m unittest tests.test_workshop_contract
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agenticops import servicenow, world
from agenticops.gateway import Gateway, PolicyDenied
from app import (
    BEDROCK_BUSY_MESSAGE,
    _bedrock_is_busy,
)
from sharepoint_survey import map_survey_fields


class GatewayPolicyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old = world.STATE_DIR
        world.STATE_DIR = Path(self.tmp.name)

    def tearDown(self):
        world.STATE_DIR = self._old
        self.tmp.cleanup()

    def test_tier1_can_run_the_matching_runbook_and_not_the_wan(self):
        from agenticops.scenarios import SCENARIOS

        pod = world.Pod.reset(7)
        SCENARIOS["release"].fire(pod)
        pod.save()
        gateway = Gateway(7, tier=1, actor="pod7-tier1")
        result = gateway.call_sync(
            "app_rollback_checkout_flag", runbook_id="rb-rollback-checkout"
        )
        self.assertTrue(result["applied"])
        with self.assertRaises(PolicyDenied):
            gateway.call_sync("meraki_set_uplink_preference", preference="wan2")

    def test_observer_cannot_write(self):
        gateway = Gateway(7, tier=0, actor="pod7-observer")
        with self.assertRaises(PolicyDenied):
            gateway.call_sync("meraki_set_uplink_preference", preference="wan2")

    def test_cross_pod_scope_is_denied(self):
        gateway = Gateway(7, tier=2, actor="pod7-netops")
        with self.assertRaises(PolicyDenied):
            gateway.call_sync("meraki_uplink_status", network_id="Pod-8-Branch")

    def test_netops_write_stays_on_its_pod(self):
        gateway = Gateway(7, tier=2, actor="pod7-netops")
        result = gateway.call_sync("meraki_set_uplink_preference", preference="wan2")
        self.assertTrue(result["applied"])
        self.assertEqual(result["preference"], "wan2")
        self.assertIn("7", result["networkId"])

    def test_tier1_runbook_requires_a_matching_fault(self):
        gateway = Gateway(7, tier=2, actor="pod7-netops")
        with self.assertRaises(PolicyDenied) as caught:
            gateway.call_sync("app_rollback_checkout_flag", runbook_id="rb-rollback-checkout")
        self.assertIn("does not match", str(caught.exception))

    def test_matching_runbook_rolls_the_flag_back(self):
        from agenticops.scenarios import SCENARIOS

        pod = world.Pod.reset(7)
        SCENARIOS["release"].fire(pod)
        pod.save()
        result = Gateway(7, tier=1, actor="pod7-runbook").call_sync(
            "app_rollback_checkout_flag", runbook_id="rb-rollback-checkout"
        )
        self.assertTrue(result["applied"])
        self.assertFalse(world.Pod.load(7).checkout_flag_flipped)

    def test_kill_switch_blocks_a_matching_write(self):
        from agenticops.scenarios import SCENARIOS

        pod = world.Pod.reset(7)
        SCENARIOS["release"].fire(pod)
        pod.killed = True
        pod.save()
        with self.assertRaises(PolicyDenied) as caught:
            Gateway(7, tier=2).call_sync(
                "app_rollback_checkout_flag", runbook_id="rb-rollback-checkout"
            )
        self.assertIn("kill switch", str(caught.exception))
        self.assertTrue(world.Pod.load(7).checkout_flag_flipped)


class ResolutionCodeTests(unittest.TestCase):
    def test_known_code_is_kept(self):
        self.assertEqual(
            servicenow._resolution_code(servicenow._HANDOFF_RESOLUTION_CODE, "recovered"),
            servicenow._HANDOFF_RESOLUTION_CODE,
        )

    def test_unknown_code_with_handoff_notes_is_not_a_permanent_fix(self):
        code = servicenow._resolution_code(
            "Solved (Permanently)",
            "WAN failover did not recover checkout. Rolled back.",
        )
        self.assertEqual(code, servicenow._HANDOFF_RESOLUTION_CODE)

    def test_unknown_code_on_a_successful_fix_uses_the_pdi_default(self):
        code = servicenow._resolution_code(
            "Resolved by change",
            "Checkout recovered after the uplink move.",
        )
        self.assertEqual(code, servicenow._DEFAULT_RESOLUTION_CODE)


class _FakeSnow:
    """In-memory Table API. Honors approval and close_code so the adapter is testable."""

    def __init__(self, approval_sticks: bool = True):
        self.approval_sticks = approval_sticks
        self.changes = {}
        self.incidents = {}
        self._n = 0

    def __call__(self, method, table, sys_id="", params=None, body=None, _retried=False):
        params = params or {}
        body = dict(body or {})
        if table == "chg_model":
            return {"configured": True, "result": [{"sys_id": "standard-model", "name": "Standard"}]}
        if table == "sysapproval_approver":
            return {"configured": True, "result": []}
        if table == "change_request":
            return self._change(method, sys_id, params, body)
        if table == "incident":
            return self._incident(method, sys_id, params, body)
        return {"error": f"unexpected table {table}", "configured": True}

    def _change(self, method, sys_id, params, body):
        if method == "POST":
            self._n += 1
            sid = f"c{self._n}"
            row = {
                "number": f"CHG900000{self._n}",
                "sys_id": sid,
                "state": "New",
                "approval": "Approved" if body.get("chg_model") else "Not Yet Requested",
                "type": "Standard" if body.get("type") == "standard" else body.get("type", ""),
                "correlation_id": body.get("correlation_id", ""),
                "short_description": body.get("short_description", ""),
            }
            self.changes[sid] = row
            return {"configured": True, "result": row}
        if method == "GET":
            if sys_id:
                return {"configured": True, "result": self.changes[sys_id]}
            query = params.get("sysparm_query") or ""
            rows = list(self.changes.values())
            if "number=" in query:
                number = query.split("number=", 1)[1].split("^", 1)[0]
                rows = [row for row in rows if row["number"] == number]
            return {"configured": True, "result": rows}
        if method == "PATCH":
            row = self.changes[sys_id]
            state = body.get("state")
            if state == "3":
                # This PDI rejects Review → Closed unless close notes are present.
                if body.get("close_code") and body.get("close_notes"):
                    row["state"] = "Closed"
                    row["close_code"] = body["close_code"]
            elif state:
                row["state"] = {
                    "-4": "Assess",
                    "-3": "Authorize",
                    "-2": "Scheduled",
                    "-1": "Implement",
                    "0": "Review",
                    "4": "Canceled",
                }.get(state, state)
            if "approval" in body and self.approval_sticks:
                row["approval"] = body["approval"].title()
            return {"configured": True, "result": row}
        return {"error": f"unexpected {method}", "configured": True}

    def _incident(self, method, sys_id, params, body):
        if method == "POST":
            self._n += 1
            sid = f"i{self._n}"
            row = {
                "number": f"INC900000{self._n}",
                "sys_id": sid,
                "state": "New",
                "close_code": "",
                "correlation_id": body.get("correlation_id", ""),
                "short_description": body.get("short_description", ""),
            }
            self.incidents[sid] = row
            return {"configured": True, "result": row}
        if method == "GET":
            if sys_id:
                return {"configured": True, "result": self.incidents[sys_id]}
            query = params.get("sysparm_query") or ""
            rows = list(self.incidents.values())
            if "number=" in query:
                number = query.split("number=", 1)[1].split("^", 1)[0]
                rows = [row for row in rows if row["number"] == number]
            return {"configured": True, "result": rows}
        if method == "PATCH":
            row = self.incidents[sys_id]
            if body.get("close_code"):
                row["close_code"] = body["close_code"]
            if body.get("state") == "6":
                row["state"] = "Resolved"
            return {"configured": True, "result": row}
        return {"error": f"unexpected {method}", "configured": True}


class ServiceNowAdapterTests(unittest.TestCase):
    def setUp(self):
        servicenow._model_cache.clear()

    def test_standard_change_approves_and_closes(self):
        fake = _FakeSnow()
        with patch.object(servicenow, "_request", fake):
            created = servicenow.snow_create_change("pod7", "failover", "move to wan2")
            number = created["change"]["number"]
            self.assertEqual(created["change"]["type"], "Standard")
            approved = servicenow.snow_set_change_approval("pod7", number, "approved")
        self.assertTrue(approved.get("ok"))
        self.assertEqual(approved["change"]["approval"], "Approved")
        self.assertEqual(approved["change"]["state"], "Closed")

    def test_stuck_approval_is_an_error(self):
        fake = _FakeSnow(approval_sticks=False)
        with patch.object(servicenow, "_request", fake):
            # Pretend a Normal change that stays Not Yet Requested.
            fake.changes["stuck"] = {
                "number": "CHG0030001",
                "sys_id": "stuck",
                "state": "New",
                "approval": "Not Yet Requested",
                "type": "Normal",
                "correlation_id": "pod7",
                "short_description": "old",
            }
            result = servicenow.snow_set_change_approval("pod7", "CHG0030001", "approved")
        self.assertFalse(result.get("ok"))
        self.assertIn("cannot approve", result.get("error") or "")

    def test_resolve_uses_server_code_not_the_models_phrase(self):
        fake = _FakeSnow()
        with patch.object(servicenow, "_request", fake):
            opened = servicenow.snow_create_incident("pod7", "slow checkout", "evidence")
            number = opened["incident"]["number"]
            resolved = servicenow.snow_resolve_incident(
                "pod7",
                "Failover did not recover checkout.",
                number=number,
                close_code="Solved (Permanently)",
            )
        self.assertTrue(resolved.get("ok"))
        self.assertEqual(resolved["incident"]["close_code"], servicenow._HANDOFF_RESOLUTION_CODE)
        self.assertEqual(resolved["incident"]["state"], "Resolved")


class SurveySubmitMappingTests(unittest.TestCase):
    def test_pre_event_keeps_the_class_location(self):
        fields = map_survey_fields({
            "survey": "pre-event",
            "submittedAt": "2026-12-08T21:00:00.000Z",
            "timezoneOffsetMinutes": 360,
            "answers": {
                "event": "Mexico City",
                "familiarity": 3,
                "personal_project": "No",
            },
        })
        self.assertEqual(fields["field_3"], "Mexico City")
        self.assertEqual(fields["field_2"], "pre-event")
        self.assertEqual(fields["field_4"], "3")

    def test_post_event_flags_selected_sessions(self):
        fields = map_survey_fields({
            "survey": "post-event",
            "submittedAt": "2026-12-09T21:00:00.000Z",
            "timezoneOffsetMinutes": 360,
            "answers": {
                "event": "Guadalajara MX",
                "overall": 5,
                "valuable_sessions": ["MCP Overview", "ThousandEyes MCP"],
            },
        })
        self.assertEqual(fields["field_3"], "Guadalajara MX")
        self.assertEqual(fields["field_9"], "1")
        self.assertEqual(fields["field_13"], "1")
        self.assertEqual(fields["field_8"], "0")
        self.assertEqual(fields["field_14"], "MCP Overview, ThousandEyes MCP")


class BedrockBusyMessageTests(unittest.TestCase):
    def test_throttle_is_a_retry_message(self):
        exc = RuntimeError("An error occurred (ThrottlingException) when calling InvokeModel")
        self.assertTrue(_bedrock_is_busy(exc))
        self.assertIn("15 seconds", BEDROCK_BUSY_MESSAGE)
        self.assertIn("send the same prompt again", BEDROCK_BUSY_MESSAGE)

    def test_other_failures_stay_generic(self):
        self.assertFalse(_bedrock_is_busy(RuntimeError("ValidationException")))


if __name__ == "__main__":
    unittest.main()
