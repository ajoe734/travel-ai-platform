import json
import unittest
from unittest import mock

from control_plane.infra.worker_failure_detector import detect_failure_signal_in_lines
from control_plane.runtime import supervisor_runtime as supervisor


class AntigravityFailureProvenanceTests(unittest.TestCase):
    def test_rotation_availability_precedes_queue_delivery(self):
        with (mock.patch.object(supervisor, "provider_info_for_agent", return_value={"auth_ready": True}),
              mock.patch.object(supervisor, "_antigravity_rotation_for_worker", return_value={"enabled": True}),
              mock.patch.object(supervisor, "provider_report_key_for_agent", return_value="lane"),
              mock.patch.object(supervisor, "select_rotation_model") as select):
            for cooling in (True, False):
                select.return_value = (None, None, cooling)
                self.assertEqual(supervisor.is_agent_dispatch_paused(
                    {}, {}, "lane", provider_report={}), cooling)

    quota = "........[2026-09-12 00:39:52] quota pause: agent=codex2 reset_in=14400s reason=You've hit your usage limit. Resets in 96h."

    def step(self, step_type, state="DONE"):
        return json.dumps({"event": "step_update", "step_update": {
            "step_type": step_type, "state": state, "tool_name": "run_command",
            "tool_info": {"parameters": {"CommandLine": "python3 -m unittest test_chair_review"},
                          "output": self.quota},
            "text": "API Error: 401 Unauthorized",
        }})

    def test_in_flight_tool_output_never_pauses_reader(self):
        # Live scans happen before a terminal result; test stdout is task data.
        for state in ("ACTIVE", "DONE", "ERROR"):
            with self.subTest(state=state):
                self.assertIsNone(detect_failure_signal_in_lines([self.step("tool", state)]))

    def test_prompts_and_responses_are_not_provider_errors(self):
        for kind in ("user_input", "agent_response"):
            with self.subTest(kind=kind):
                self.assertIsNone(detect_failure_signal_in_lines([self.step(kind)]))

    def test_native_rejection_after_tool_output_still_pauses(self):
        for error in (
            "Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 116h50m26s.",
            "individual QUOTA reached. Resets in 61h.",
            "Error: Individual quota reached. Resets in 61h.",
            "API Error: 401 Unauthorized",
        ):
            with self.subTest(error=error):
                event = json.dumps({"event": "result", "result": {"status": "ERROR", "error": error}})
                signal = detect_failure_signal_in_lines([self.step("tool"), event])
                self.assertIsNotNone(signal)
                self.assertEqual(signal.reason, error)
                self.assertTrue(signal.provider_pause_authorized)

    def test_stream_error_step_still_detected(self):
        event = json.dumps({"event": "step_update", "step_update": {
            "step_type": "error_message", "error_message": "Error: Individual quota reached"}})
        signal = detect_failure_signal_in_lines([self.step("tool"), event])
        self.assertIsNotNone(signal)
        self.assertTrue(signal.provider_pause_authorized)

    def test_raw_rejection_after_tool_output_still_detected(self):
        signal = detect_failure_signal_in_lines([self.step("tool"), "Error: Individual quota reached"])
        self.assertIsNotNone(signal)
        self.assertEqual(signal.source, "raw_process_line")
        self.assertTrue(signal.provider_pause_authorized)

    def test_group_quota_native_sources_and_success_precedence(self):
        reason = "Model quota exhausted for gemini group"
        step = json.dumps({"event": "step_update", "step_update": {
            "step_type": "error_message", "error_message": reason}})
        result = json.dumps({"event": "result", "result": {"status": "ERROR", "error": reason}})
        for line, source in ((reason, "raw_process_line"), (step, "antigravity_stream_error_message"),
                             (result, "antigravity_stream_result_error")):
            with self.subTest(source=source):
                signal = detect_failure_signal_in_lines([line])
                self.assertIsNotNone(signal)
                self.assertEqual(signal.source, source)
                self.assertTrue(signal.provider_pause_authorized)
                self.assertEqual(signal.reason, reason)
                self.assertEqual(supervisor.classify_worker_failure(
                    {}, {"provider": "gemini"}, signal.reason)["kind"], "quota_terminal")
                for status in ("DONE", "OK"):
                    done = json.dumps({"event": "result", "result": {"status": status, "response": reason}})
                    self.assertIsNone(detect_failure_signal_in_lines([line, done]))

    def test_group_quota_cannot_be_authorized_by_embedded_text(self):
        reason = "Model quota exhausted for gemini group"
        cases = [
            ["exec", reason], ["tokens used", reason], ["> " + reason],
            [json.dumps({"type": "result", "is_error": True, "result": reason})],
            [json.dumps({"error": reason})],
        ]
        for kind in ("tool", "agent_response", "user_input"):
            cases.append([json.dumps({"event": "step_update", "step_update": {
                "step_type": kind, "error_message": reason, "text": reason,
                "tool_info": {"output": reason}}})])
        for lines in cases:
            with self.subTest(lines=lines):
                self.assertIsNone(detect_failure_signal_in_lines(lines))

        for event in (
            {"event": "result", "result": {"status": "ERROR", "response": reason}},
            {"event": "result", "result": {"status": "ERROR", "error": "Reported: " + reason}},
            {"type": "auto_retry_end", "success": False, "finalError": reason},
        ):
            with self.subTest(event=event):
                signal = detect_failure_signal_in_lines([json.dumps(event)])
                self.assertIsNotNone(signal)
                self.assertFalse(signal.provider_pause_authorized)

    def test_bare_quota_requires_native_terminal_error(self):
        error = "Individual quota reached. Resets in 61h."
        for kind in ("tool", "user_input", "agent_response"):
            with self.subTest(step_type=kind):
                event = json.dumps({"event": "step_update", "step_update": {
                    "step_type": kind, "state": "ERROR", "text": error,
                    "error_message": error,
                }})
                self.assertIsNone(detect_failure_signal_in_lines([event]))
        done = json.dumps({"event": "result", "result": {"status": "DONE", "error": error}})
        self.assertIsNone(detect_failure_signal_in_lines([done]))
        response = json.dumps({"event": "result", "result": {"status": "ERROR", "response": error}})
        signal = detect_failure_signal_in_lines([response])
        self.assertIsNotNone(signal)
        self.assertFalse(signal.provider_pause_authorized)
        # A non-prefix lookalike must not acquire quota authority.
        lookalike = json.dumps({"event": "result", "result": {
            "status": "ERROR", "error": "Reported: Individual quota reached"}})
        signal = detect_failure_signal_in_lines([lookalike])
        self.assertIsNotNone(signal)
        self.assertFalse(signal.provider_pause_authorized)

    def test_original_supervisor_pause_and_shared_pool_selection_boundary(self):
        # Simulate native log receipts only; no provider call or active release
        # activation. Keep classifier, pause registry and selection unmocked.
        error = "Individual quota reached. Resets in 61h."
        identity = {"quota_pool": "agy:shared-account", "fingerprint": "account-a"}
        config = {"agents": {
            "gemini": {"provider": "gemini"},
            "gemini2": {"provider": "gemini2"},
        }}
        report = {"providers": {
            agent: {"auth_ready": True, "identity": identity}
            for agent in ("gemini", "gemini2")
        }}
        for live in (True, False):
            for authoritative in (True, False):
                with self.subTest(live=live, authoritative=authoritative):
                    result = {"status": "ERROR", ("error" if authoritative else "response"): error}
                    signal = detect_failure_signal_in_lines([
                        json.dumps({"event": "result", "result": result})])
                    self.assertIsNotNone(signal)
                    self.assertEqual(signal.provider_pause_authorized, authoritative)
                    state = {}
                    worker = {"provider": "gemini", "agent_id": "gemini", "pid": 12345,
                              "identity": identity}
                    with (mock.patch.object(supervisor, "console_log"),
                          mock.patch.object(supervisor, "terminate_worker_pid"),
                          mock.patch.object(supervisor, "maybe_reassign_task_after_worker_failure", return_value=None),
                          mock.patch.object(supervisor, "finalize_terminal_worker_outcome")):
                        self.assertEqual(supervisor.handle_worker_failure_signal(
                            config, state, report, worker, signal, current_mode="execution", live=live),
                            (True, True))
                    self.assertEqual(supervisor.classify_worker_failure(config, worker, error)["kind"],
                                     "quota_terminal")
                    pauses = state.get("provider_pauses", {})
                    self.assertEqual("pool:agy:shared-account" in pauses, authoritative)
                    for agent in ("gemini", "gemini2"):
                        self.assertEqual(supervisor.is_agent_dispatch_paused(
                            config, state, agent, provider_report=report), authoritative)
