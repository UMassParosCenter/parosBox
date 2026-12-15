"""Authenticated control API for the services on one parosBox."""
import hmac
import json
import os
from pathlib import Path
import pickle
import re
import socket
import subprocess

from dotenv import load_dotenv
from flask import Flask, request
from waitress import serve

from processor import pointer_snapshot


ROOT = Path(__file__).resolve().parent
PROCESSOR = "paros-processor.service"
PROPERTIES = "Id,LoadState,ActiveState,SubState,Result,MainPID,NRestarts,ActiveEnterTimestamp"


def command(*args, timeout=10):
    return subprocess.run(args, check=True, capture_output=True, text=True, timeout=timeout).stdout.strip()


def service_status(units, *, scope):
    output = command("systemctl", scope, "show", "--no-pager", f"--property={PROPERTIES}", *units)
    states = {}
    for block in output.split("\n\n"):
        fields = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
        if "Id" in fields:
            states[fields["Id"]] = fields
    return states


def create_app(hostname, sensor_ids, data_loc, token, revision=None):
    if not token:
        raise ValueError("Missing PAROS_CONTROL_TOKEN; run setup.sh --control")
    samplers = {}
    for sensor in sensor_ids:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", sensor):
            raise ValueError(f"Invalid sensor ID: {sensor!r}")
        samplers[sensor] = f"paros-sampler-{sensor}.service"

    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = 1024
    authorization = f"Bearer {token}".encode()

    @app.before_request
    def authenticate():
        if not hmac.compare_digest(request.headers.get("Authorization", "").encode(), authorization):
            return {"error": "Unauthorized"}, 401, {"WWW-Authenticate": "Bearer"}

    @app.after_request
    def no_cache(response):
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.errorhandler(OSError)
    @app.errorhandler(subprocess.SubprocessError)
    def unavailable(exc):
        app.logger.error("Service command failed: %s", exc)
        return {"error": "Service command failed"}, 503

    def status_response(units, sensors, *, include_exporter=False):
        services = service_status(units, scope="--user")
        if include_exporter:
            services.update(service_status(["prometheus-node-exporter.service"], scope="--system"))
        result = {"hostname": hostname, "revision": revision, "services": services}
        try:
            result["pointers"] = pointer_snapshot(data_loc, hostname, sensors, ROOT / "pointer.pickle")
        except (OSError, pickle.UnpicklingError, EOFError, ValueError, TypeError) as exc:
            result["pointers"] = {}
            result["pointer_error"] = str(exc) or "Empty checkpoint file"
        return result

    @app.get("/status")
    def status():
        units = [PROCESSOR, *samplers.values(), "paros-control.service"]
        return status_response(units, samplers, include_exporter=True)

    @app.get("/samplers/<sensor_id>/status")
    def sampler_status(sensor_id):
        if sensor_id not in samplers:
            return {"error": "Unknown sampler"}, 404
        return status_response([samplers[sensor_id]], [sensor_id])

    @app.get("/processor/status")
    def processor_status():
        return status_response([PROCESSOR], samplers)

    @app.post("/samplers/<sensor_id>/<any(start,stop,restart):action>")
    @app.post("/processor/<any(start,stop,restart):action>")
    def change_service(action, sensor_id=None):
        unit = PROCESSOR if sensor_id is None else samplers.get(sensor_id)
        if unit is None:
            return {"error": "Unknown sampler"}, 404
        command("systemctl", "--user", action, unit, timeout=100)
        status = {"start": "started", "stop": "stopped", "restart": "restarted"}
        return {"status": status[action], "unit": unit}

    return app


def main():
    load_dotenv(ROOT / ".env")
    hostname = socket.gethostname()
    config = json.loads((ROOT / "sensor_configs" / f"{hostname}.json").read_text())
    try:
        revision = command("git", "-C", str(ROOT), "rev-parse", "HEAD")
    except (OSError, subprocess.SubprocessError):
        revision = None
    app = create_app(hostname, [s["sensor_id"] for s in config["sensors"]],
                     os.environ["PAROS_DATA_LOCATION"], os.getenv("PAROS_CONTROL_TOKEN"), revision)
    address = command("tailscale", "ip", "-4")
    if not address:
        raise RuntimeError("No Tailscale IPv4 address")
    serve(app, host=address, port=int(os.getenv("PAROS_CONTROL_PORT", "8080")),
          max_request_body_size=1024)


if __name__ == "__main__":
    main()
