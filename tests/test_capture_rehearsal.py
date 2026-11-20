"""Tests for the isolated capture rehearsal."""

import json
import os
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import Mock

from scripts.bbx_capture import CaptureWriter
from scripts.bbx_capture.rehearsal_gateway import observe_eviction
from scripts.bbx_capture.rehearsal_security import check_security


ROOT = Path(__file__).resolve().parents[1]


class TestEvictionObservation(unittest.TestCase):
    def test_timeout_does_not_count_as_eviction(self):
        reader, writer = socket.socketpair()
        with reader, writer:
            reader.settimeout(0.01)
            self.assertEqual(observe_eviction(reader), {"observation": "timeout", "evicted": False})
            writer.sendall(b"x")
            self.assertEqual(observe_eviction(reader), {"observation": "data", "evicted": False})
            writer.shutdown(socket.SHUT_WR)
            self.assertEqual(observe_eviction(reader), {"observation": "eof", "evicted": True})

    def test_connection_reset_counts_as_eviction(self):
        reader = Mock(spec=socket.socket)
        reader.recv.side_effect = ConnectionResetError
        self.assertEqual(observe_eviction(reader), {"observation": "connection_reset", "evicted": True})

    def test_other_io_errors_propagate(self):
        reader = Mock(spec=socket.socket)
        reader.recv.side_effect = OSError
        with self.assertRaises(OSError):
            observe_eviction(reader)


class TestSecurityRehearsal(unittest.TestCase):
    def test_real_hooks_staged_index_and_allowlist(self):
        with tempfile.TemporaryDirectory(prefix="bbx-security-rehearsal-") as directory:
            root = Path(directory).resolve()
            home = root / "home"
            home.mkdir(mode=0o700)
            env = {"PATH": os.environ["PATH"], "HOME": str(home), "GIT_CONFIG_NOSYSTEM": "1",
                   "CODEX_BLACKBOX_CONFIG_DIR": str(root / "config"),
                   "CODEX_BLACKBOX_LOG_DIR": str(root / "logs")}
            capture = root / "capture.jsonl"
            passed = check_security(ROOT / "plugin", root / "security", env, CaptureWriter(capture).write)
            frames = [json.loads(line) for line in capture.read_text().splitlines()]

        evidence = {frame["event"]: frame["payload"] for frame in frames}
        self.assertTrue(passed, frames)
        staged = {frame["payload"]["case"]: frame["payload"]["rc"] for frame in frames
                  if frame["event"] == "check_staged_case"}
        self.assertEqual(staged, {"exact_2mib_allow": 0, "over_2mib_1b_deny": 1,
                                  "allow_large_assets_exempt": 0, "out_of_scope_deny": 1,
                                  "root_facade_deny": 1})
        self.assertTrue(evidence["post_tool_use"]["raw_diag_local"])
        self.assertTrue(evidence["stop"]["event_logged"])
        self.assertTrue(evidence["triage_outbound_check"]["passed"])


if __name__ == "__main__":
    unittest.main()
