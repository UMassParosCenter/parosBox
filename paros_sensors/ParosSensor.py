import datetime
import logging
import os
import signal
from time import monotonic

class ParosSensor:

    SYNC_INTERVAL_SECONDS = 2.0

    def __init__(self, box_id, sensor_id, data_loc):
        # Instance Vars
        self.box_id = box_id
        self.sensor_id = sensor_id
        self.data_loc = data_loc
        self._data_file = None
        self._sync_deadline = None

        # create data dir if needed
        os.makedirs(os.path.join(self.data_loc, self.sensor_id), exist_ok=True)

    def run(self):
        # Let systemd stops use the drivers' existing Ctrl-C cleanup path.
        previous = signal.signal(signal.SIGTERM, signal.default_int_handler)
        try:
            self.samplingLoop()
        finally:
            signal.signal(signal.SIGTERM, previous)
            self.close()

    def _sync_file(self):
        self._data_file.flush()
        # Linux supports fdatasync; fall back to fsync on other platforms.
        getattr(os, "fdatasync", os.fsync)(self._data_file.fileno())
        self._sync_deadline = None

    def _sync_if_due(self):
        if self._sync_deadline is None or monotonic() < self._sync_deadline:
            return
        try:
            self._sync_file()
        except OSError:
            logging.exception("Sensor %s: failed to sync %s", self.sensor_id, self._data_file.name)
            raise

    def close(self):
        if self._data_file is None:
            return
        try:
            with self._data_file:
                self._sync_file()
        except OSError:
            logging.exception("Sensor %s: failed to sync or close %s", self.sensor_id, self._data_file.name)
            raise
        finally:
            self._data_file = None
            self._sync_deadline = None

    def addSample(self, p):
        # get system timestamp
        sys_timestamp = datetime.datetime.now(datetime.UTC)

        # add additional info to sample
        p.time(sys_timestamp)
        p.tag("id", self.sensor_id)

        # add point to data file as line protocol format
        # this makes it easier for the processor to use
        # and it also makes it easier to manually upload
        # to influxdb if something should go wrong
        cur_data_file = os.path.join(self.data_loc, self.sensor_id, sys_timestamp.strftime('%Y-%m-%d-%H'))
        serialized_point = p.to_line_protocol()
        if self._data_file is not None and self._data_file.name != cur_data_file:
            self.close()

        try:
            if self._data_file is None:
                # Line buffering exposes each complete sample to the processor immediately.
                self._data_file = open(cur_data_file, "a", encoding="utf-8", newline="\n", buffering=1)
            self._data_file.write(f"{serialized_point}\n")
        except OSError:
            logging.exception("Sensor %s: failed to append to %s", self.sensor_id, cur_data_file)
            raise

        if self._sync_deadline is None:
            self._sync_deadline = monotonic() + self.SYNC_INTERVAL_SECONDS
        else:
            self._sync_if_due()
