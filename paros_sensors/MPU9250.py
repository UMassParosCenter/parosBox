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
from time import sleep
import logging

class MPU9250(ParosSerialSensor):
    BAUDRATE = 115200

    @staticmethod
    def auto_detect(line):
        parts = line.strip().split(',')
        if not line.endswith('\n') or len(parts) != 7 or not parts[0].isdigit():
            return None
        try:
            if all(math.isfinite(float(value)) for value in parts[1:]):
                return 0  # Firmware sends time, acceleration and gyro, but no ID.
        except ValueError:
            pass
        return None

    @staticmethod
    def enable_imu_mode(mode_pin):
        # Import only on hardware using an IMU, not during other probes.
        import RPi.GPIO as GPIO
        GPIO.setmode(GPIO.BOARD)
        GPIO.setup(mode_pin, GPIO.OUT)
        GPIO.output(mode_pin, GPIO.LOW)
        return GPIO

    @staticmethod
    def reset_esp32(port):
        port.setDTR(False)
        sleep(0.1)
        port.setDTR(True)

    def __init__(self, box_id, sensor_id, data_loc, device_file, modePin):
        self.gpio = self.enable_imu_mode(modePin)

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

        # Reset ESP32
        self.reset_esp32(self.sensorPort)
        
        # Let the ESP32 boot up (waits until it sees a sample)
        in_parts = []
        bootup_limit = 30
        i = 1
        while len(in_parts) != 7:
            if i > bootup_limit:
                logging.critical("ESP32 did not come up properly after reset")
                exit(1)

            strIn = super().readSerial()
            if strIn is not None:
                in_parts = strIn.split(",")

            i += 1

        self.box_id = box_id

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

                strIn = super().readSerial()

                if strIn is None:
                    fail_count += 1
                    continue

                in_parts = strIn.strip().split(",")

                # Validation
                if len(in_parts) != 7:
                    fail_count += 1
                    continue

                p = influxdb_client.Point(self.box_id)
                p.field("imu_time", float(in_parts[0]))
                p.field("accelX", float(in_parts[1]))
                p.field("accelY", float(in_parts[2]))
                p.field("accelZ", float(in_parts[3]))
                p.field("gyroX", float(in_parts[4]))
                p.field("gyroY", float(in_parts[5]))
                p.field("gyroZ", float(in_parts[6]))

                ParosSensor.addSample(self, p)

            except KeyboardInterrupt:
                logging.info("Stopping sampling")
                self.gpio.cleanup()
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
    parser.add_argument("mode_gpio_pin", help="Physical pin number for GPIO pin to set mode", type=int)
    args = parser.parse_args()

    cur_sensor = MPU9250(
        socket.gethostname(),
        args.sensor_id,
        os.getenv("PAROS_DATA_LOCATION"),
        args.device,
        args.mode_gpio_pin
    )
    cur_sensor.run()
