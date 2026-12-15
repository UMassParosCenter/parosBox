"""The local sensor inventory shared by setup, the processor and control."""
import json
import os
from pathlib import Path
import re
import sys


CONFIG_PATH = Path(__file__).resolve().with_name(".sensors.json")


def validate_sensors(sensors):
    if not isinstance(sensors, list) or not sensors:
        raise ValueError("Expected a nonempty 'sensors' array")
    ids = set()
    ports = set()
    for row in sensors:
        if not isinstance(row, dict):
            raise ValueError("Each sensor must be an object")
        sensor_id = row.get("sensor_id")
        driver = row.get("driver")
        args = row.get("args")
        if not isinstance(sensor_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", sensor_id):
            raise ValueError(f"Invalid sensor ID: {sensor_id!r} (use a string)")
        if sensor_id in ids:
            raise ValueError(f"Duplicate sensor ID: {sensor_id}")
        if not isinstance(driver, str) or not re.fullmatch(r"[A-Za-z0-9_]+\.py", driver):
            raise ValueError(f"Invalid driver for {sensor_id}")
        if not isinstance(args, str) or not args.strip() or re.search(r"[\r\n\t]", args):
            raise ValueError(f"Invalid device arguments for {sensor_id}")
        port = os.path.realpath(args.split()[0])
        if port in ports:
            raise ValueError(f"Multiple samplers configured for {port}")
        ids.add(sensor_id)
        ports.add(port)


def load_sensors():
    config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    sensors = config.get("sensors") if isinstance(config, dict) else None
    validate_sensors(sensors)
    return sensors


if __name__ == "__main__":
    # setup.sh consumes only validated rows, without evaluating shell commands.
    try:
        for sensor in load_sensors():
            print(sensor["sensor_id"], sensor["driver"], sensor["args"], sep="\t")
    except (OSError, ValueError) as exc:
        sys.exit(f"{CONFIG_PATH}: {exc}")
