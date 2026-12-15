"""Identify attached parosBox instruments and create a local .sensors.json."""
import argparse
import json
import os
from pathlib import Path
import re
import sys
import tempfile

import serial

from paros_sensors.MPU9250 import MPU9250
from paros_sensors.Paros_600016BIS import Paros_600016BIS
from paros_sensors.Paros_MET5 import Paros_MET5
from paros_sensors.Young_81000 import Young_81000
from paros_sensors.Young_86000 import Young_86000
from sensor_config import CONFIG_PATH, validate_sensors


def serial_ports(dev=Path("/dev")):
    """Prefer persistent links. A single USB adapter can appear under all three names."""
    ports = {}
    for pattern in ("serial/by-id/*", "serial/by-path/*", "ttyUSB*", "ttyACM*"):
        for path in sorted(dev.glob(pattern)):
            if path.exists():
                ports.setdefault(path.resolve(), str(path))
    return list(ports.values())


def records(port, terminator, attempts):
    # Opening mid-record, changing baud and ESP32 startup can all produce noise.
    for _ in range(attempts):
        raw = port.read_until(terminator, size=256)
        if raw.endswith(terminator):
            try:
                yield raw.decode("ascii")
            except UnicodeDecodeError:
                continue


def probe_barometer(port):
    # Both drivers use the same serial-number command. Only request continuous
    # samples from a device that positively identified itself as a barometer.
    for _ in range(2):
        port.reset_input_buffer()
        port.write(b"*0100SN\r\n")
        for line in records(port, b"\n", 3):
            match = re.fullmatch(r"\*0001SN=([0-9]+)", line.strip())
            if match:
                break
        else:
            continue
        serial_number = match.group(1)
        try:
            port.write(b"*0100P4\r\n")
            for line in records(port, b"\n", 6):
                for driver in (Paros_600016BIS, Paros_MET5):
                    sensor_id = driver.auto_detect(line, serial_number)
                    if sensor_id is not None:
                        return driver, sensor_id
        finally:
            port.write(b"*0100SN\r\n")  # Stop P4 even on timeout or Ctrl-C.
        raise ValueError(f"Barometer {serial_number} returned no recognizable P4 measurement")
    return None


def probe_port(device, imu_pin=None):
    with serial.Serial(device, Young_81000.BAUDRATE, timeout=0.5, write_timeout=1,
                       exclusive=True) as port:
        # Listen before transmitting. The wind sensors stream continuously.
        for driver, terminator in ((Young_81000, b"\r"), (Young_86000, b"\r"), (MPU9250, b"\n")):
            port.baudrate = driver.BAUDRATE
            port.reset_input_buffer()
            for line in records(port, terminator, 3):
                sensor_id = driver.auto_detect(line)
                if sensor_id is not None:  # 0 is a match without a hardware ID.
                    return driver, sensor_id

        port.baudrate = Paros_600016BIS.BAUDRATE
        match = probe_barometer(port)
        if match is not None or imu_pin is None:
            return match

        # The ESP32 reads the mode pin only at boot. Do not drive a GPIO
        # unless the installer explicitly supplied the physical board pin.
        gpio = MPU9250.enable_imu_mode(imu_pin)
        try:
            port.reset_input_buffer()
            MPU9250.reset_esp32(port)
            for line in records(port, b"\n", 12):
                sensor_id = MPU9250.auto_detect(line)
                if sensor_id is not None:
                    return MPU9250, sensor_id
        finally:
            gpio.cleanup(imu_pin)
    return None


def discover(devices, imu_pin=None):
    sensors = []
    for device in devices:
        print(f"Probing {device}...", file=sys.stderr)
        match = probe_port(device, imu_pin)
        if match is None:
            print(f"No supported sensor detected on {device}", file=sys.stderr)
            continue
        driver, sensor_id = match
        args = device
        if driver is MPU9250:
            if imu_pin is None:
                raise ValueError(f"MPU9250 on {device}: specify its physical mode pin with --imu-pin")
            args += f" {imu_pin}"
        sensors.append({"driver": driver.__name__ + ".py", "sensor_id": sensor_id, "args": args})

    if not sensors:
        raise ValueError("No supported sensors detected; check connections, permissions and IMU pin")

    # A reported ID (including the string "0") must stay intact. Anonymous
    # devices get distinct string IDs for their units, data and checkpoints.
    reserved = {s["sensor_id"] for s in sensors if s["sensor_id"] != 0}
    next_id = 0
    for sensor in sensors:
        if sensor["sensor_id"] == 0:
            while str(next_id) in reserved:
                next_id += 1
            sensor["sensor_id"] = str(next_id)
            next_id += 1
    validate_sensors(sensors)
    return {"sensors": sensors}


def save_config(config):
    # Publish a complete file without overwriting a concurrently created one.
    with tempfile.NamedTemporaryFile(mode="w", dir=CONFIG_PATH.parent, encoding="utf-8") as tmp:
        json.dump(config, tmp, indent=4)
        tmp.write("\n")
        tmp.flush()
        os.fsync(tmp.fileno())
        os.link(tmp.name, CONFIG_PATH)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ports", nargs="*", help="Specific serial paths (default: USB serial devices)")
    parser.add_argument("--imu-pin", type=int,
                        help="Physical GPIO board pin wired to the MPU9250 mode input")
    parser.add_argument("--dry-run", action="store_true", help="Probe and print JSON without saving")
    args = parser.parse_args()
    if not args.dry_run:
        if CONFIG_PATH.exists():
            parser.error(".sensors.json already exists; use --dry-run to preview a new scan")
        if CONFIG_PATH.with_name("pointer.pickle").exists():
            print("Existing upload checkpoints found. Keep the original sensor IDs when reviewing "
                  ".sensors.json so the processor can resume each backlog.", file=sys.stderr)
    try:
        config = discover(args.ports or serial_ports(), args.imu_pin)
        if not args.dry_run:
            save_config(config)
            print(f"Created {CONFIG_PATH}. Review sensor IDs and devices before running setup.sh.",
                  file=sys.stderr)
        print(json.dumps(config, indent=4))
    except (OSError, ValueError, ImportError, RuntimeError) as exc:
        sys.exit(f"Sensor discovery failed: {exc}")


if __name__ == "__main__":
    main()
