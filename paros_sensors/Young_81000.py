import os
if __package__:
    from .ParosSensor import ParosSensor
    from .ParosSerialSensor import ParosSerialSensor
else:
    from ParosSensor import ParosSensor
    from ParosSerialSensor import ParosSerialSensor
import serial
import argparse
import socket
import pathlib
import logging
import math


# Wire order for CUSTOM 789AB and 789AB5, respectively. InfluxDB stores
# named fields, so its serialized field order need not match wire order.
LEGACY_COLUMNS = (
    "speed_3d", "azimuth", "elevation", "speed_of_sound", "sonic_temperature",
)
UVW_COLUMNS = LEGACY_COLUMNS + ("u", "v", "w")

# Model 81000 manual, sections 1 and 6.7, for m/s, degrees and Celsius.
# Elevation can be reported to +/-90 even though accuracy is rated to +/-60.
FIELD_RANGES = {
    "speed_3d": (0, 40),
    "azimuth": (0, 359.9),
    "elevation": (-90, 90),
    "speed_of_sound": (300, 360),
    "sonic_temperature": (-50, 50),
    "u": (-40, 40),
    "v": (-40, 40),
    "w": (-40, 40),
}


def parse_sample(line):
    """Parse a complete CR-terminated CUSTOM 789AB or 789AB5 record.

    Missing UVW remains absent for legacy sensors; never manufacture zeros.
    Values are sensor-native (PCAR uses m/s and degrees Celsius).
    Numeric validity does not establish acoustic measurement quality.
    """
    if not isinstance(line, str) or not line.endswith('\r'):
        raise ValueError("Incomplete sonic record")
    # A CRLF stream leaves its LF at the start of the next read_until(CR).
    payload = line[:-1].lstrip('\n')
    if '\r' in payload or '\n' in payload:
        raise ValueError("Multiple sonic records in one read")
    parts = payload.split()
    if len(parts) not in (len(LEGACY_COLUMNS), len(UVW_COLUMNS)):
        raise ValueError("Expected 5 (789AB) or 8 (789AB5) values")
    fields = {}
    for name, part in zip(UVW_COLUMNS, parts):
        value = float(part)
        low, high = FIELD_RANGES[name]
        if not math.isfinite(value) or not low <= value <= high:
            raise ValueError(f"{name} outside [{low}, {high}]: {value}")
        fields[name] = value
    return fields


class Young_81000(ParosSerialSensor):
    BAUDRATE = 38400

    @staticmethod
    def auto_detect(line):
        try:
            parse_sample(line)
        except ValueError:
            return None
        return 0  # CUSTOM 789AB and 789AB5 have no sensor ID.

    def __init__(self, box_id, sensor_id, data_loc, device_file):
        super().__init__(
            box_id,
            sensor_id,
            data_loc,
            device_file,
            ser_baud=self.BAUDRATE,
            ser_bytesize=serial.EIGHTBITS,
            ser_parity=serial.PARITY_NONE,
            ser_stopbits=serial.STOPBITS_ONE,
            ser_timeout=1.0
        )

        self.box_id = box_id
        logging.info(f"Starting RM Young 81000 sampler for sensor id {sensor_id}")

    def samplingLoop(self):
        import influxdb_client

        fail_count = 0
        synchronized = False

        while True:
            try:
                if fail_count > 10:
                    logging.critical("Stopping due to too many data failures")
                    exit(1)

                line = super().readSerial(b'\r')

                # The tail of an eight-field record can look like a five-field
                # record. At startup or after a fragment, discard through one CR.
                # An empty timeout consumed no bytes, so keep the current state.
                if line and line.endswith('\r'):
                    if not synchronized:
                        synchronized = True
                        continue
                elif line != '':
                    synchronized = False

                try:
                    fields = parse_sample(line)
                except ValueError as exc:
                    fail_count += 1
                    logging.warning("Invalid RM Young 81000 record (%s/11): %s", fail_count, exc)
                    continue

                fail_count = 0

                p = influxdb_client.Point(self.box_id)
                for name, value in fields.items():
                    p.field(name, value)

                ParosSensor.addSample(self, p)

            except KeyboardInterrupt:
                logging.info("Stopping sampling...")
                exit(0)


if __name__ == "__main__":
    from dotenv import load_dotenv

    logging.basicConfig(level=logging.INFO)

    file_path = pathlib.Path(__file__).parent.resolve()
    load_dotenv(f"{file_path}/../.env")

    if os.getenv("PAROS_DATA_LOCATION") is None:
        logging.critical("Unable to find environment variable PAROS_DATA_LOCATION. Does .env exist?")
        exit(1)

    parser = argparse.ArgumentParser()
    parser.add_argument("sensor_id", help="Sensor ID Number", type=str)
    parser.add_argument("device", help="Device file for serial connection", type=str)
    args = parser.parse_args()

    cur_sensor = Young_81000(
        socket.gethostname(),
        args.sensor_id,
        os.getenv("PAROS_DATA_LOCATION"),
        args.device
    )
    cur_sensor.run()
