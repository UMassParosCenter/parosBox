"""Offline sensor discovery, including the serial command/response sequence."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import pickle
import tempfile
import unittest
from unittest.mock import patch

import control
import detect_sensors as detect
from processor import parosProcessor
import sensor_config


SONIC = b"5.00 36.9 0.0 343.20 20.10 -3.00 +4.00 -0.00\r"
IMU = b"12856,0.100,-0.100,0.987,0.002,0.050,-1.203\r\n"
BARO = b"*0001V,09/28/26 18:02:51.002000,1013.50"
SN = b"*0100SN\r\n"
P4 = b"*0100P4\r\n"


def wind_record(sensor_id):
    payload = f"{sensor_id} 3.15 120.0 00".encode()
    checksum = 0
    for c in payload:
        checksum ^= c
    return payload + f"*{checksum:02X}\r".encode()


class Port:
    def __init__(self, baudrate, sample, sn=None):
        self.native_baud = baudrate
        self.sample = sample
        self.sn = sn
        self.commands = []
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.closed = True

    def reset_input_buffer(self):
        pass

    def write(self, command):
        if self.baudrate != self.native_baud or command not in (SN, P4):
            raise AssertionError(f"Unexpected write: {command!r} at {self.baudrate}")
        self.commands.append(command)

    def read_until(self, terminator, size):
        if self.baudrate != self.native_baud:
            return b"\xff" + terminator
        if self.sn is not None:
            if not self.commands:
                return b""
            if self.commands[-1] == SN:
                return b"*0001SN=" + self.sn + b"\r\n"
        return self.sample[:size]


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.config = Path(tmp) / ".sensors.json"
        self.enterContext(patch.object(detect, "CONFIG_PATH", self.config))
        self.enterContext(patch.object(sensor_config, "CONFIG_PATH", self.config))
        self.enterContext(redirect_stderr(StringIO()))
        self.output = self.enterContext(redirect_stdout(StringIO()))
        self.ports = {}
        self.enterContext(patch.object(detect.serial, "Serial", side_effect=self.open_port))

    def open_port(self, device, baudrate, **kwargs):
        self.assertTrue(kwargs["exclusive"])
        port = self.ports[device]
        port.baudrate = baudrate
        return port

    def test_all_five_drivers_and_id_collisions(self):
        self.ports = {
            "/dev/a": Port(38400, SONIC),
            "/dev/b": Port(115200, BARO + b"\r\n", b"001234"),
            "/dev/c": Port(115200, BARO + b",42.2,21.75\r\n", b"142999"),
            "/dev/d": Port(9600, wind_record("0")),
            "/dev/e": Port(115200, IMU),
        }
        with patch("sys.argv", ["detect_sensors.py", "--imu-pin", "36", *self.ports]):
            detect.main()
        rows = sensor_config.load_sensors()
        self.assertEqual(json.loads(self.output.getvalue())["sensors"], rows)
        self.assertEqual([(r["driver"], r["sensor_id"]) for r in rows], [
            ("Young_81000.py", "1"), ("Paros_600016BIS.py", "001234"),
            ("Paros_MET5.py", "142999"), ("Young_86000.py", "0"), ("MPU9250.py", "2"),
        ])
        self.assertEqual(rows[-1]["args"], "/dev/e 36")
        for path, port in self.ports.items():
            self.assertTrue(port.closed)
            self.assertEqual(port.commands, [SN, P4, SN] if port.sn else [])

    def test_rejects_partial_or_invalid_readings_and_stops_p4(self):
        self.assertIsNone(detect.Young_86000.auto_detect(wind_record("X").decode().replace("3.15", "3.16")))
        self.assertIsNone(detect.Young_81000.auto_detect(SONIC[:-1].decode()))
        self.assertIsNone(detect.MPU9250.auto_detect("1,2,3,4,5,nan,7\r\n"))
        for sample in (BARO, BARO + b",42.2,NaN\r\n", b"bad record\r\n"):
            port = self.ports["/dev/b"] = Port(115200, sample, b"123456")
            with self.subTest(sample=sample), self.assertRaises(ValueError):
                detect.probe_port("/dev/b")
            self.assertEqual(port.commands[-2:], [P4, SN])
            self.assertTrue(port.closed)

    def test_silent_imu_requires_explicit_gpio_and_releases_it(self):
        port = self.ports["/dev/imu"] = Port(115200, b"")
        with (patch.object(detect.MPU9250, "enable_imu_mode") as enable,
              patch.object(detect.MPU9250, "reset_esp32",
                           side_effect=lambda device: setattr(device, "sample", IMU))):
            self.assertIsNone(detect.probe_port("/dev/imu"))
            enable.assert_not_called()
            self.assertEqual(detect.probe_port("/dev/imu", 36), (detect.MPU9250, 0))
            enable.assert_called_once_with(36)
            enable.return_value.cleanup.assert_called_once_with(36)

    def test_no_match_and_duplicate_ids_do_not_create_config(self):
        with patch("sys.argv", ["detect_sensors.py", "/dev/a", "/dev/b"]):
            for data in (b"", wind_record("A")):
                self.ports = {path: Port(115200 if not data else 9600, data) for path in ("/dev/a", "/dev/b")}
                with self.assertRaises(SystemExit):
                    detect.main()
                self.assertFalse(self.config.exists())

    def test_reviewed_inventory_and_existing_checkpoints_are_used(self):
        self.ports["/dev/a"] = Port(38400, SONIC)
        pointer = self.config.with_name("pointer.pickle")
        pointer.write_bytes(pickle.dumps({"C2": ["2026-09-28-18", 528127]}))
        pointer_before = pointer.read_bytes()
        with patch("sys.argv", ["detect_sensors.py", "--dry-run", "/dev/a"]):
            detect.main()
        self.assertFalse(self.config.exists())
        with patch("sys.argv", ["detect_sensors.py", "/dev/a"]):
            detect.main()
        row = sensor_config.load_sensors()[0]
        self.assertEqual(row["sensor_id"], "0")
        row["sensor_id"] = "C2"
        self.config.write_text(json.dumps({"sensors": [row]}))
        with patch.object(parosProcessor, "POINTER_PATH", pointer), patch("processor.influxdb_client.InfluxDBClient"):
            processor = parosProcessor("unused", "", "", "", "")
        self.assertEqual(processor.sensors, ["C2"])
        self.assertEqual(pointer.read_bytes(), pointer_before)
        with (patch.dict(os.environ, {"PAROS_DATA_LOCATION": "unused", "PAROS_CONTROL_TOKEN": "token"}),
              patch.object(control, "load_dotenv"), patch.object(control, "serve") as serve,
              patch.object(control, "command", return_value="100.64.0.1"),
              patch.object(control, "service_status", return_value={}),
              patch.object(control, "ROOT", self.config.parent)):
            control.main()
            client = serve.call_args.args[0].test_client()
            response = client.get("/samplers/C2/status", headers={"Authorization": "Bearer token"})
            self.assertEqual(response.json["pointers"]["C2"]["offset"], 528127)

    def test_existing_config_is_never_overwritten_or_probed(self):
        self.config.write_text("existing")
        with (patch("sys.argv", ["detect_sensors.py"]), patch.object(detect, "serial_ports") as scan,
              self.assertRaises(SystemExit)):
            detect.main()
        scan.assert_not_called()
        self.assertEqual(self.config.read_text(), "existing")

    @unittest.skipIf(os.name == "nt", "Linux device links")
    def test_usb_port_aliases_prefer_stable_names(self):
        dev = self.config.parent
        (dev / "ttyUSB0").touch()
        (dev / "ttyACM1").touch()
        for directory in ("by-id", "by-path"):
            folder = dev / "serial" / directory
            folder.mkdir(parents=True)
            (folder / "adapter").symlink_to(dev / "ttyUSB0")
        self.assertEqual(detect.serial_ports(dev),
                         [str(dev / "serial/by-id/adapter"), str(dev / "ttyACM1")])
