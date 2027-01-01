"""Offline regression tests for the live Python toolkit dispatch path."""
import copy
import json
import pathlib
import tempfile
import unittest
from unittest.mock import Mock, patch

import muse_chat as muse


class ToolApprovalTests(unittest.TestCase):
    def dispatch(self, cfg, name="web_search", allowed=False, expected="touch"):
        daemon = muse.Daemon.__new__(muse.Daemon)
        daemon.cfg = cfg
        trace = []
        daemon.event = Mock()
        daemon.approve = Mock(side_effect=lambda *args: (
            trace.append("approve") or allowed, "approved" if allowed else "denied"))
        effect = Mock(side_effect=lambda *args: trace.append("effect") or "ok")
        daemon.tool_send_file = effect
        req = {"tool": name}
        if name == "files_send":
            req["path"] = "~/document.txt"
        target, describe = muse.TOOLS[name]
        with patch.dict(muse.TOOLS, {name: (effect if target else None, describe)}):
            result = daemon.run_request(req)
        daemon.approve.assert_called_once()
        self.assertEqual(daemon.approve.call_args.args[2], expected)
        self.assertEqual(trace, ["approve", "effect"] if allowed else ["approve"])
        self.assertEqual(effect.call_count, int(allowed))
        self.assertEqual(daemon.event.call_args.args[0]["state"], "done" if allowed else "denied")
        self.assertEqual(result, "ok" if allowed else "the owner did not approve this (denied)")

    def test_fresh_config_all_tools_require_approval(self):
        for name in muse.TOOLS:
            with self.subTest(tool=name):
                self.dispatch(copy.deepcopy(muse.DEFAULT_CONFIG), name,
                              expected="ask" if name == "schedule_list" else "touch")

    def test_legacy_auto_overrides_inherit_valid_default(self):
        for name in ("web_search", "web_fetch", "mcp_list"):
            for default in ("ask", "touch"):
                with self.subTest(tool=name, default=default):
                    self.dispatch({"policy": {name: "auto"}, "default_policy": default}, name,
                                  allowed=True, expected=default)

    def test_legacy_auto_default_is_not_authority(self):
        self.dispatch({"policy": {"web_search": "auto"}, "default_policy": "auto"})
        self.dispatch({"default_policy": "auto"})

    def test_explicit_ask_and_touch_remain_distinct(self):
        for tier in ("ask", "touch"):
            self.dispatch({"policy": {"files_send": tier}, "default_policy": "touch"},
                          "files_send", allowed=True, expected=tier)

    def test_invalid_config_cannot_skip_or_downgrade(self):
        for value in ("typo", [], 7, False, None):
            with self.subTest(value=value):
                self.dispatch({"policy": {"web_search": value}, "default_policy": "ask"})
        self.dispatch({"policy": ["auto"], "default_policy": "ask"})
        self.dispatch({"default_policy": "typo"})

    def test_example_config_matches_runtime_policy(self):
        example = json.loads((pathlib.Path(muse.__file__).parent / "config.example.json").read_text())
        self.assertEqual(example["policy"], muse.DEFAULT_CONFIG["policy"])
        self.assertEqual(example["default_policy"], muse.DEFAULT_CONFIG["default_policy"])

    def test_unknown_tool_never_executes(self):
        daemon = muse.Daemon.__new__(muse.Daemon)
        daemon.cfg = {"default_policy": "auto"}
        daemon.event = Mock()
        daemon.approve = Mock()
        daemon.tool_send_file = Mock()
        self.assertIn("unknown tool", daemon.run_request({"tool": "not_a_tool"}))
        daemon.approve.assert_not_called()
        daemon.tool_send_file.assert_not_called()

    def test_actual_approval_gate_denies_timeout_and_failed_touch(self):
        for decision, match, timeout, expected in (
            ("approve", True, 10, True), ("approve", False, 10, False),
            ("deny", True, 10, False), (None, True, 0, False),
        ):
            with self.subTest(decision=decision, match=match):
                with tempfile.TemporaryDirectory() as tmp:
                    daemon = muse.Daemon.__new__(muse.Daemon)
                    daemon.cfg = {"default_policy": "touch", "approval_timeout": timeout}
                    daemon.pending = {}
                    daemon.event = Mock()
                    daemon.broadcast = Mock()
                    effect = Mock(return_value="ok")
                    fingerprint = Mock(return_value=match)
                    def notify(*args):
                        if "--action" in args and decision:
                            (pathlib.Path(tmp) / "fixed.dec").write_text(decision)
                        return ""
                    with patch.object(muse, "DEC_DIR", tmp), patch.object(muse.secrets, "token_hex", return_value="fixed"), \
                         patch.object(muse, "notify", side_effect=notify), patch.object(muse, "touch_prompt", fingerprint), \
                         patch.dict(muse.TOOLS, {"web_search": (effect, lambda _: "search")}):
                        daemon.run_request({"tool": "web_search"})
                    self.assertEqual(effect.call_count, int(expected))
                    self.assertEqual(fingerprint.call_count, int(decision == "approve"))
                    self.assertEqual(daemon.pending, {})


if __name__ == "__main__":
    unittest.main()
