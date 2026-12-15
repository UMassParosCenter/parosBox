import argparse
import influxdb_client
import pathlib
from dotenv import load_dotenv
import os
import datetime
import pickle
import re
import socket
import sqlite3
import logging
from contextlib import closing, contextmanager
from time import monotonic, sleep, time
import tempfile
from influxdb_client.rest import ApiException
from sensor_config import load_sensors

class parosProcessor:

    POINTER_PATH = 'pointer.pickle'
    MAXIMUM_UPLOAD_SIZE = 600  # Maximum # of lines/datapoints for each upload
    LOOP_PERIOD = 1  # Loop timing control period
    MAX_RECORD_BYTES = 65536  # Longest line accepted as a single record
    HOUR_GRACE = 5  # Seconds to wait after an hour ends for its last samples to be written
    UPLOADED_PATH = 'uploaded.db'  # Finished data files waiting to be deleted
    DELETE_AFTER = 24 * 60 * 60  # Seconds to keep a data file after it finishes uploading
    DELETE_PERIOD = 10 * 60  # Seconds between checks for files to delete

    def __init__(self, data_loc, influx_host, influx_org, influx_bucket, influx_token):
        #
        # Instance Vars
        #

        # Parameters
        self.data_loc = data_loc
        self.influx_bucket = influx_bucket
        self.hostname = socket.gethostname()

        # InfluxDB Objects
        self.influx_client = influxdb_client.InfluxDBClient(
            url=influx_host,
            token=influx_token,
            org=influx_org
        )
        self.influx_write_api = self.influx_client.write_api(write_options=influxdb_client.client.write_api.SYNCHRONOUS, debug=True)

        # List of Sensors
        self.sensors = [sensor["sensor_id"] for sensor in load_sensors()]

        #
        # Pointer File Creation
        #
        cur_time = datetime.datetime.now(datetime.UTC)
        file_hour = cur_time.strftime('%Y-%m-%d-%H')

        for sensor in self.sensors:
            cur_pointer = self.getPointer(sensor)
            if cur_pointer is None:
                logging.info(f"Adding new sensor {sensor} to pointer file")
                self.setPointer(sensor, file_hour, 0)

        # Sensors that are no longer in the config keep their pointer until the rest
        # of their data files have been uploaded.
        self.removed_sensors = [sensor for sensor in self.getPointer() if sensor not in self.sensors]
        for sensor in self.removed_sensors:
            logging.info("Sensor %s is not in the sensor config, uploading its remaining files from %s",
                         sensor, self.getPointer(sensor))

    def getPointer(self, sensor_id = None):
        if os.path.isfile(self.POINTER_PATH):
            # An empty or corrupt checkpoint must not silently reset the backlog.
            with open(self.POINTER_PATH, 'rb') as f:
                # pickle files are opened in binary mode
                cur_pointer = pickle.load(f)
                # If a sensor_id is requested, send only that. Otherwise, send the whole dict
                if sensor_id is None:
                    return cur_pointer
                else:
                    if sensor_id in cur_pointer:
                        return cur_pointer[sensor_id]
                    else:
                        return None
        else:
            # return none if the file doesn't exist
            return None

    def setPointer(self, sensor_id, hour, offset):
        # get the current pointer to update its value
        cur_pointer = self.getPointer()
        if cur_pointer is None:
            cur_pointer = {}

        cur_pointer[sensor_id] = [hour, offset]
        self.__savePointers(cur_pointer)
        logging.debug("Updated pointer for %s to %s:%d", sensor_id, hour, offset)

    def removePointer(self, sensor_id):
        pointers = self.getPointer()
        del pointers[sensor_id]
        self.__savePointers(pointers)

    def __savePointers(self, pointers):
        # Replace the whole file atomically, so a stopped writer cannot truncate it.
        path = pathlib.Path(self.POINTER_PATH)
        tmp = tempfile.NamedTemporaryFile(dir=path.parent, prefix='.pointer-', delete=False)
        try:
            with tmp:
                pickle.dump(pointers, tmp)
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp.name, path)
        finally:
            pathlib.Path(tmp.name).unlink(missing_ok=True)

    @contextmanager
    def __openUploaded(self):
        # Commits on success, rolls back on error and always closes
        with closing(sqlite3.connect(self.UPLOADED_PATH)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS uploaded "
                       "(sensor TEXT, hour TEXT, size INTEGER, finished REAL, PRIMARY KEY (sensor, hour))")
            yield db

    def markUploaded(self, sensor, hour, size):
        """Record that a whole data file is done, so it can be deleted later."""
        try:
            with self.__openUploaded() as db:
                db.execute("INSERT OR REPLACE INTO uploaded VALUES (?, ?, ?, ?)", (sensor, hour, size, time()))
        except sqlite3.Error as exc:
            # Never hold up uploads for this. The file just stays on disk.
            logging.error("Sensor %s: %s will not be deleted automatically: %s", sensor, hour, exc)

    def deleteUploaded(self):
        """Delete data files that finished uploading at least DELETE_AFTER seconds ago."""
        pointers = self.getPointer() or {}
        deleted = 0
        with self.__openUploaded() as db:
            rows = db.execute("SELECT sensor, hour, size FROM uploaded WHERE finished <= ?",
                              (time() - self.DELETE_AFTER,)).fetchall()
            for sensor, hour, size in rows:
                if sensor in pointers and pointers[sensor][0] <= hour:
                    continue  # The pointer was moved back to upload this file again
                path = pathlib.Path(self.data_loc, sensor, hour)
                try:
                    cur_size = path.stat().st_size
                    if cur_size == size:
                        path.unlink()
                        deleted += 1
                    else:
                        # e.g. samples written while the system clock was behind
                        logging.warning("Keeping %s: it was %d bytes when uploaded but is now %d", path, size, cur_size)
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    logging.error("Unable to delete %s: %s", path, exc)
                    continue
                db.execute("DELETE FROM uploaded WHERE sensor = ? AND hour = ?", (sensor, hour))
        if deleted:
            logging.info("Deleted %d uploaded data files", deleted)

    @classmethod
    def read_batch(cls, cur_path, cur_offset, hostname):
        """Return complete records and their end position in the original file."""
        records = []
        prefix = hostname.encode() + b','
        with open(cur_path, 'rb') as f:
            size = os.fstat(f.fileno()).st_size
            if not 0 <= cur_offset <= size:
                raise ValueError(f"{cur_path}: offset {cur_offset} outside file of {size} bytes")
            f.seek(cur_offset)
            while len(records) < cls.MAXIMUM_UPLOAD_SIZE:
                # A run of NULs may directly precede a valid measurement, without
                # an intervening newline. Consume only the NULs, in bounded chunks.
                start = f.tell()
                while (chunk := f.peek(1)).startswith(b'\x00'):
                    f.read(len(chunk) - len(chunk.lstrip(b'\x00')))
                pos = f.tell()
                if pos != start:
                    logging.warning("%s: NUL gap [%d, %d), %d bytes", cur_path, start, pos, pos - start)
                line = f.readline(cls.MAX_RECORD_BYTES)
                if not line:
                    break
                if line in (b'\n', b'\r\n'):
                    continue
                if not line.endswith(b'\n') and len(line) < cls.MAX_RECORD_BYTES:
                    # EOF mid-record. In the current hour the writer may still be
                    # appending it. In a past hour it was cut off (e.g. power loss)
                    # and can never complete; the caller drops it when changing hours.
                    break
                try:
                    if not line.endswith(b'\n'):
                        raise ValueError("oversized record")
                    if not line.startswith(prefix) or b'\x00' in line:
                        raise ValueError("unexpected measurement prefix or embedded NUL")
                    records.append(line.decode('utf-8'))
                except ValueError as exc:
                    # Send any preceding complete records first. On the next pass
                    # hold this sensor at the damaged record, not the next hour.
                    if records:
                        break
                    raise ValueError(f"{cur_path} byte {pos}: {exc}; prefix={line[:60]!r}") from exc
                cur_offset = f.tell()
        return ''.join(records), cur_offset, len(records)

    def __processSensor(self, sensor):
        cur_sensor_dir = os.path.join(self.data_loc, sensor)  # Find the sensor data path in the filesystem
        cur_file,cur_offset = self.getPointer(sensor)  # Get the state of the current pointer for this sensor
        start_offset = cur_offset
        cur_path = os.path.join(cur_sensor_dir, cur_file)  # Get full path of the current data file

        # this stored the output line-protocol for the given sensors during this loop
        output_lp = ""
        cur_pointer_time = datetime.datetime.strptime(cur_file, '%Y-%m-%d-%H')  # Create a datetime object from the stored hour

        num_lines = 0  # initialize num_lines var for later

        # A configured sensor stops at data that can't be uploaded. A removed one gives
        # up on that file (and keeps it), so it can still finish.
        removed = sensor in self.removed_sensors
        failure = None

        try:
            output_lp,cur_offset,num_lines = self.read_batch(cur_path, cur_offset, self.hostname)
        except FileNotFoundError:
            # Empty hours are normal, but a missing partially uploaded file isn't.
            if not removed and (cur_offset or not os.path.isdir(cur_sensor_dir)):
                raise
        except ValueError as e:
            if not removed:
                raise
            failure = e

        if output_lp:
            try:
                self.influx_write_api.write(
                    bucket = self.influx_bucket,
                    record = output_lp
                )
            except Exception as e:
                error = RuntimeError(f"InfluxDB rejected or failed to accept {cur_path} "
                                     f"bytes [{start_offset}, {cur_offset}): {e}")
                # Only these mean the data itself is bad. Anything else (network, token,
                # server error) may work later.
                if not (removed and isinstance(e, ApiException) and e.status in (400, 422)):
                    raise error from e
                failure = error
                num_lines = 0

        if output_lp and failure is None:
            # Only commit the raw byte offset after the synchronous write succeeds.
            self.setPointer(sensor, cur_file, cur_offset)
            logging.debug("Uploaded %d records from %s through byte %d", num_lines, cur_path, cur_offset)
        else:
            # Nothing new to send
            # This will execute if the program is running too fast (not an issue)
            # or if the file is no longer being written to. In this case usually
            # it is time to switch to the next hour of data. This also allows the processor
            # to "find" the next available file if the program is running behind without
            # having to list the whole directory of files and sort them, which takes
            # a long time
            if self.__isHourOver(cur_pointer_time):
                # Verify that the sensors aren't time traveling before
                # switching to the new file
                if failure:
                    logging.error("Sensor %s: giving up on the rest of %s from byte %d, keeping the file: %s",
                                  sensor, cur_path, start_offset, failure)
                elif os.path.isfile(cur_path):
                    size = os.path.getsize(cur_path)
                    if size > cur_offset:
                        logging.warning("Sensor %s: dropping incomplete final record in %s, bytes [%d, %d)",
                                        sensor, cur_path, cur_offset, size)
                    # Before moving the pointer, so a crash in between can't lose track of the file
                    self.markUploaded(sensor, cur_file, size)

                if removed:
                    # No new data is expected, so go straight to the next file that exists
                    cur_file = self.__getNextFile(cur_sensor_dir, cur_file)
                    if cur_file is None:
                        self.removePointer(sensor)
                        self.removed_sensors.remove(sensor)
                        logging.info("Sensor %s: no data files left to upload, removed from pointer file", sensor)
                        return num_lines
                else:
                    cur_pointer_time += datetime.timedelta(hours=1)
                    cur_file = cur_pointer_time.strftime('%Y-%m-%d-%H')
                cur_offset = 0

                self.setPointer(sensor, cur_file, cur_offset)
                if start_offset:
                    logging.info("Sensor %s: reached end of %s, moving to %s UTC", sensor, cur_path, cur_file)
            elif failure:
                # The sampler may still be writing this file, so it's too early to give up
                raise failure

        # Returns the number of lines uploaded to influxdb
        return num_lines

    def __isHourOver(self, hour):
        now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
        return now >= hour + datetime.timedelta(hours=1, seconds=self.HOUR_GRACE)

    def __getNextFile(self, sensor_dir, hour):
        # Returns the first hourly file after the given hour, or None if there isn't one
        try:
            names = os.listdir(sensor_dir)
        except FileNotFoundError:
            return None
        return min((name for name in names if re.fullmatch(r'\d{4}-\d{2}-\d{2}-\d{2}', name) and name > hour),
                   default=None)

    def processorLoop(self):
        # Main loop
        retry_after = {}
        next_delete = 0
        while True:
            try:
                # Record system time when starting an iteration
                loop_start_time = datetime.datetime.now()
                max_num_lines = 0  # stores the maximum numnber of lines sent during this iteration

                # loop through each sensor and poll files
                for sensor in self.sensors + self.removed_sensors:
                    if monotonic() < retry_after.get(sensor, 0):
                        continue
                    try:
                        cur_num_lines = self.__processSensor(sensor)
                    except Exception as exc:
                        logging.error("Sensor %s: %s. Retrying in 15s.", sensor, exc)
                        retry_after[sensor] = monotonic() + 15
                        continue

                    # if this is a maximum, update
                    if cur_num_lines > max_num_lines:
                        max_num_lines = cur_num_lines

                if monotonic() >= next_delete:
                    try:
                        self.deleteUploaded()
                    except Exception as exc:
                        logging.error("Unable to delete uploaded data files: %s", exc)
                    next_delete = monotonic() + self.DELETE_PERIOD

                # Timing control portion of the loop. Usually, there is no reason for the program to
                # be looping as fast as possible, so we wait until the current system time is at least
                # 1 second past the time when the iteration started. The exception is that if the program
                # needs to catch up, which is evident by the lines being sent being equal to maximum upload,
                # then we want the program to keep looping without control until it is stable again
                if max_num_lines < self.MAXIMUM_UPLOAD_SIZE:
                    while datetime.datetime.now() < loop_start_time + datetime.timedelta(seconds=self.LOOP_PERIOD):
                        sleep(0.01)

            except KeyboardInterrupt:
                # Handles ctrl+c events
                logging.info("Stopping processor from key interrupt")
                exit(0)

def pointer_snapshot(data_loc, hostname, sensor_ids=None, pointer_path=None):
    """Read one checkpoint for the CLI and control API without creating a processor."""
    with open(pointer_path or parosProcessor.POINTER_PATH, 'rb') as f:
        pointers = pickle.load(f)
    if not isinstance(pointers, dict):
        raise ValueError("Invalid pointer file")

    snapshot = {}
    for sensor in pointers if sensor_ids is None else sensor_ids:
        info = snapshot[sensor] = {}
        if sensor not in pointers:
            info["error"] = "No checkpoint for this sensor"
            continue
        try:
            hour, offset = pointers[sensor]
            datetime.datetime.strptime(hour, '%Y-%m-%d-%H')
            if type(offset) is not int or offset < 0:
                raise ValueError("Invalid checkpoint offset")
            info.update(hour=hour, offset=offset)
            path = pathlib.Path(data_loc) / sensor / hour
            size = path.stat().st_size
            info.update(file_size=size, remaining_bytes=max(0, size - offset))
            data, end, count = parosProcessor.read_batch(path, offset, hostname)
            info.update(next_offset=end, complete_lines=count,
                        first=data.partition('\n')[0][:120] if count else None,
                        skipped_bytes=end - offset - len(data.encode('utf-8')))
        except (TypeError, ValueError, OSError) as exc:
            info["error"] = str(exc)
    return snapshot


def inspect_pointers(data_loc):
    failed = False
    for sensor, info in pointer_snapshot(data_loc, socket.gethostname()).items():
        if "error" in info:
            logging.error("%s: %s", sensor, info["error"])
            failed = True
            continue
        path = pathlib.Path(data_loc) / sensor / info["hour"]
        if info["complete_lines"]:
            logging.info("%s: %d complete lines, next batch bytes [%d, %d), first=%r",
                         path, info["complete_lines"], info["offset"], info["next_offset"], info["first"])
        elif info["remaining_bytes"]:
            logging.info("%s: incomplete final record, %d bytes from byte %d", path, info["remaining_bytes"], info["offset"])
        else:
            logging.info("%s: no records before EOF from byte %d", path, info["offset"])
    if failed:
        raise SystemExit(1)

def main():
    # Setup logging
    logging.basicConfig(level=logging.INFO)

    # Read .env file
    file_path = pathlib.Path(__file__).parent.resolve()
    load_dotenv(f"{file_path}/.env")
    parser = argparse.ArgumentParser()
    parser.add_argument('--inspect', action='store_true',
                        help='Preview the next batch per sensor without writing to InfluxDB or changing pointers.')
    if parser.parse_args().inspect:
        inspect_pointers(os.environ["PAROS_DATA_LOCATION"])
        return

    # Defined required env variables
    required_envs = [
        "PAROS_DATA_LOCATION",
        "PAROS_INFLUXDB_HOST",
        "PAROS_INFLUXDB_ORG",
        "PAROS_INFLUXDB_BUCKET",
        "PAROS_INFLUXDB_TOKEN"
    ]

    for env_item in required_envs:
        if os.getenv(env_item) is None:
            logging.critical(f"Unable to find environment variable {env_item}. Does .env exist?")
            exit(1)

    # Create processor
    processor = parosProcessor(
        os.getenv("PAROS_DATA_LOCATION"),
        os.getenv("PAROS_INFLUXDB_HOST"),
        os.getenv("PAROS_INFLUXDB_ORG"),
        os.getenv("PAROS_INFLUXDB_BUCKET"),
        os.getenv("PAROS_INFLUXDB_TOKEN")
    )

    # Main loop in the main thread
    logging.info("Starting processing loop...")
    processor.processorLoop()

if __name__ == "__main__":
    main()
