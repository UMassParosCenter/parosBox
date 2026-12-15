import serial
import os
import math
if __package__:
    from .ParosSensor import ParosSensor
    from .ParosSerialSensor import ParosSerialSensor
else:
    from ParosSensor import ParosSensor
    from ParosSerialSensor import ParosSerialSensor
import pathlib
import argparse
import socket
import logging

class Young_86000(ParosSerialSensor):
    BAUDRATE = 9600

    @classmethod
    def auto_detect(cls, line):
        if not line.endswith('\r'):
            return None
        record = line.strip()
        payload, _, checksum = record.partition('*')
        parts = payload.split()
        if len(parts) < 4 or parts[-1] != '00' or len(checksum) != 2:
            return None
        try:
            if int(checksum, 16) != cls.__xor_checksum(record):
                return None
            if not all(math.isfinite(float(value)) for value in parts[1:3]):
                return None
        except ValueError:
            return None
        return parts[0]

    def __init__(self, box_id, sensor_id, data_loc, device_file):
        super().__init__(
            box_id,
            sensor_id,
            data_loc,
            device_file,
            ser_baud = self.BAUDRATE,
            ser_bytesize = serial.EIGHTBITS,
            ser_parity = serial.PARITY_NONE,
            ser_stopbits = serial.STOPBITS_ONE,
            ser_timeout=1.0
        )

        self.box_id = box_id

        test_line = super().readSerial(b'\r')
        input_parts = test_line.split(" ")

        if input_parts[0] == self.sensor_id:
            # found sensor
            logging.info(f"Found anemometer with id {sensor_id}")
        else:
            logging.critical(f"Unable to find anemometer with id {sensor_id}")
            exit(1)

    @staticmethod
    def __xor_checksum(string):
        result = 0

        # Finding the index of the asterisk in the string
        asterisk_index = string.find('*')

        # Performing XOR operation on characters before the asterisk
        for char in string[:asterisk_index]:
            result ^= ord(char)

        return result

    def samplingLoop(self):
        import influxdb_client

        # count failures
        fail_count = 0

        while True:
            try:
                if fail_count > 10:
                    logging.critical("Stopping due to too many data failures")
                    self.stopSampling()
                    exit(1)

                strIn = super().readSerial(b'\r')

                if strIn is None:
                    fail_count += 1
                    continue

                in_parts = strIn.strip().split(" ")

                # verification step
                verification_parts = in_parts[-1].split("*")
                if len(verification_parts) != 2:
                    continue

                if verification_parts[0] != "00":
                    # status code error
                    fail_count += 1
                    continue

                # verify checksum
                checksum = int(verification_parts[1],16)
                calc_checksum = self.__xor_checksum(strIn)
                if calc_checksum != checksum:
                    # continue if bad checksum (this often happens on the first read)
                    fail_count += 1
                    continue

                cur_speed = float(in_parts[1])
                cur_direction = float(in_parts[2])

                # covert to cartesian
                angle_rad = math.radians(cur_direction)
                u = cur_speed * math.cos(angle_rad)
                v = cur_speed * math.sin(angle_rad)

                p = influxdb_client.Point(self.box_id)
                p.field("speed", cur_speed)
                p.field("direction", cur_direction)
                p.field("u", u)
                p.field("v", v)

                ParosSensor.addSample(self, p)

            except KeyboardInterrupt:
                logging.info("Stopping sampling")
                exit(0)

if __name__ == "__main__":
    from dotenv import load_dotenv

    # load .env file
    file_path = pathlib.Path(__file__).parent.resolve()
    load_dotenv(f"{file_path}/../.env")

    required_envs = [
        "PAROS_DATA_LOCATION"
    ]

    for env_item in required_envs:
        if os.getenv(env_item) is None:
            logging.critical(f"Unable to find environment variable {env_item}. Does .env exist?")
            exit(1)

    parser = argparse.ArgumentParser()
    parser.add_argument("sensor_id", help="Sensor ID Number", type=str)
    parser.add_argument("device", help="Device file for serial connection", type=str)
    args = parser.parse_args()

    cur_sensor = Young_86000(
        socket.gethostname(),
        args.sensor_id,
        os.getenv("PAROS_DATA_LOCATION"),
        args.device
    )
    cur_sensor.run()
