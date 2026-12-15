"""Offline API tests with real checkpoint files and mocked systemd commands."""
from pathlib import Path
import pickle
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import control
import processor


AUTH = {"Authorization": "Bearer test-box-token"}
HOUR = "2026-09-28-18"


class ControlTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.pointer = self.root / "pointer.pickle"
        self.enterContext(patch.object(control, "ROOT", self.root))
        self.command = self.enterContext(patch.object(control, "command"))
        self.command.side_effect = self.systemctl
        app = control.create_app("parosC2", ["C2", "141906"], self.root, "test-box-token")
        self.client = app.test_client()

    def systemctl(self, program, scope, action, *args, **kwargs):
        self.assertEqual(program, "systemctl")
        if action in ("start", "stop", "restart"):
            self.assertEqual(scope, "--user")
            return ""
        self.assertEqual(action, "show")
        if scope == "--system":
            self.assertEqual([arg for arg in args if arg.endswith(".service")],
                             ["prometheus-node-exporter.service"])
            return "Id=prometheus-node-exporter.service\nActiveState=active"
        self.assertEqual(scope, "--user")
        self.assertNotIn("prometheus-node-exporter.service", args)
        states = {
            "paros-processor.service": "ActiveState=active\nSubState=running",
            "paros-sampler-C2.service": "ActiveState=failed\nResult=exit-code",
            "paros-sampler-141906.service": "ActiveState=inactive\nSubState=dead",
            "paros-control.service": "ActiveState=active\nSubState=running",
        }
        return "\n\n".join(f"Id={unit}\nLoadState=loaded\n{states[unit]}"
                           for unit in args if unit.endswith(".service"))

    def test_all_commands_require_the_box_token(self):
        with self.assertRaises(ValueError):
            control.create_app("parosC2", [], self.root, "")
        endpoints = [("GET", "/status")]
        for base in ("/processor", "/samplers/C2"):
            endpoints.append(("GET", f"{base}/status"))
            endpoints.extend(("POST", f"{base}/{action}") for action in ("start", "stop", "restart"))
        for method, path in endpoints:
            for headers in ({}, {"Authorization": "Bearer wrong-box"}):
                with self.subTest(path=path, headers=headers):
                    response = self.client.open(path, method=method, headers=headers)
                    self.assertEqual(response.status_code, 401)
        self.command.assert_not_called()

    def test_rejects_unknown_samplers_and_unsupported_actions(self):
        for sensor in ("unconfigured", "C2.service", "C2%20ssh", "C2;reboot"):
            base = f"/samplers/{sensor}"
            self.assertEqual(self.client.get(f"{base}/status", headers=AUTH).status_code, 404)
            for action in ("start", "stop", "restart"):
                self.assertEqual(self.client.post(f"{base}/{action}", headers=AUTH).status_code, 404)
        for base in ("/processor", "/samplers/C2"):
            self.assertEqual(self.client.post(f"{base}/disable", headers=AUTH).status_code, 404)
            self.assertEqual(self.client.post(f"{base}/status", headers=AUTH).status_code, 405)
            for action in ("start", "stop", "restart"):
                self.assertEqual(self.client.get(f"{base}/{action}", headers=AUTH).status_code, 405)
        self.command.assert_not_called()

    def test_service_actions_only_target_the_requested_user_unit(self):
        for base, unit in (("/samplers/C2", "paros-sampler-C2.service"),
                           ("/processor", "paros-processor.service")):
            for action, result in (("stop", "stopped"), ("start", "started"), ("restart", "restarted")):
                with self.subTest(base=base, action=action):
                    self.command.reset_mock()
                    response = self.client.post(f"{base}/{action}", headers=AUTH)
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.json, {"unit": unit, "status": result})
                    self.command.assert_called_once()
                    self.assertEqual(self.command.call_args.args, ("systemctl", "--user", action, unit))

    def test_individual_status_limits_services_and_checkpoint_previews(self):
        checkpoint = pickle.dumps({"C2": [HOUR, 0], "141906": [HOUR, 0]})
        self.pointer.write_bytes(checkpoint)
        (self.root / "141906").mkdir()
        (self.root / "141906" / HOUR).write_bytes(b"parosC2,id=141906 value=1013.2 123456789\n")
        response = self.client.get("/samplers/141906/status", headers=AUTH)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.json["services"]), ["paros-sampler-141906.service"])
        self.assertEqual(response.json["services"]["paros-sampler-141906.service"]["ActiveState"], "inactive")
        self.assertEqual(list(response.json["pointers"]), ["141906"])
        self.assertEqual(response.json["pointers"]["141906"]["complete_lines"], 1)

        response = self.client.get("/processor/status", headers=AUTH)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.json["services"]), ["paros-processor.service"])
        self.assertEqual(set(response.json["pointers"]), {"141906", "C2"})
        self.assertIn("error", response.json["pointers"]["C2"])
        self.assertEqual(self.pointer.read_bytes(), checkpoint)

    def test_failed_restart_does_not_report_success(self):
        self.command.side_effect = subprocess.CalledProcessError(1, "systemctl", stderr="private details")
        with self.assertLogs(level="ERROR"):
            response = self.client.post("/processor/restart", headers=AUTH)
        self.assertEqual(response.status_code, 503)
        self.assertNotIn(b"private details", response.data)

    def test_status_previews_raw_offsets_and_isolates_damaged_sensor(self):
        record = b"parosC2,id=C2 speed_3d=5.0 123456789\n"
        gap = b"\0" * 244
        for sensor, data in (("C2", record + gap + record * 601), ("141906", b"broken\n")):
            (self.root / sensor).mkdir()
            (self.root / sensor / HOUR).write_bytes(data)
        checkpoint = pickle.dumps({"C2": [HOUR, len(record)], "141906": [HOUR, 0]})
        self.pointer.write_bytes(checkpoint)
        with self.assertLogs(level="WARNING"):
            response = self.client.get("/status", headers=AUTH)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["services"]["paros-sampler-C2.service"]["ActiveState"], "failed")
        self.assertEqual(response.json["services"]["prometheus-node-exporter.service"]["ActiveState"], "active")
        pointers = response.json["pointers"]
        self.assertIn("error", pointers["141906"])
        self.assertEqual(pointers["C2"]["offset"], len(record))
        self.assertEqual(pointers["C2"]["next_offset"], len(gap) + 601 * len(record))
        self.assertEqual(pointers["C2"]["skipped_bytes"], len(gap))
        self.assertEqual(pointers["C2"]["complete_lines"], 600)
        self.assertEqual(pointers["C2"]["first"], record.decode().strip())
        self.assertNotIn(b"test-box-token", response.data)
        with (patch.object(processor.parosProcessor, "POINTER_PATH", self.pointer),
              patch("socket.gethostname", return_value="parosC2"),
              self.assertLogs(level="INFO") as logs,
              self.assertRaises(SystemExit) as failed):
            processor.inspect_pointers(self.root)
        self.assertEqual(failed.exception.code, 1)
        self.assertIn("600 complete lines", "\n".join(logs.output))
        self.assertEqual(self.pointer.read_bytes(), checkpoint)

    def test_unreadable_checkpoint_preserves_service_status_and_original_file(self):
        for contents in (None, b"", b"\xff"):
            if contents is not None:
                self.pointer.write_bytes(contents)
            response = self.client.get("/status", headers=AUTH)
            self.assertEqual(response.status_code, 200)
            self.assertIn("pointer_error", response.json)
            self.assertEqual(response.json["services"]["paros-processor.service"]["SubState"], "running")
            if contents is None:
                self.assertFalse(self.pointer.exists())
            else:
                self.assertEqual(self.pointer.read_bytes(), contents)
