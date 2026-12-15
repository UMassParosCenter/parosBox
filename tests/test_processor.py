"""Exercise file deletion and removed sensors against real files and a fake InfluxDB."""
import datetime
import logging
from pathlib import Path
import pickle
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import processor
from processor import ApiException, parosProcessor

DAY = 24 * 60 * 60


def hour(ago):
    return (datetime.datetime.now(datetime.UTC) - datetime.timedelta(hours=ago)).strftime('%Y-%m-%d-%H')


def line(value):
    return f'box,id=x value={value} 1\n'


class ProcessorTests(unittest.TestCase):
    def setUp(self):
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data = self.root / 'data'
        self.data.mkdir()
        for patcher in (patch.object(parosProcessor, 'POINTER_PATH', self.root / 'pointer.pickle'),
                        patch.object(parosProcessor, 'UPLOADED_PATH', self.root / 'uploaded.db'),
                        patch('processor.socket.gethostname', return_value='box'),
                        patch('processor.influxdb_client.InfluxDBClient')):
            patcher.start()
            self.addCleanup(patcher.stop)

    def file(self, sensor, name, content):
        path = self.data / sensor / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(content.encode())
        return path

    def start(self, pointers, configured=('live',)):
        (self.root / 'pointer.pickle').write_bytes(pickle.dumps(pointers))
        return self.restart(configured)

    def restart(self, configured=('live',)):
        with patch('processor.load_sensors', return_value=[{'sensor_id': s} for s in configured]):
            self.processor = parosProcessor(str(self.data), '', '', '', '')
        self.sent = []
        self.write = self.processor.influx_write_api.write
        self.write.side_effect = lambda bucket, record: self.sent.append(record)
        return self.processor

    def step(self, sensor, times=1):
        for _ in range(times):
            self.processor._parosProcessor__processSensor(sensor)

    def pointers(self):
        return pickle.loads((self.root / 'pointer.pickle').read_bytes())

    def delete(self, after):
        with patch('processor.time', return_value=time.time() + after):
            self.processor.deleteUploaded()

    # Deletion

    def test_finished_file_is_deleted_after_24_hours_even_across_a_restart(self):
        old = self.file('live', hour(4), line(0))           # never seen by this processor
        done = self.file('live', hour(3), line(1) + 'box,id=x val')  # cut-off final record
        empty = self.file('live', hour(2), '')
        self.start({'live': [hour(3), 0]})
        self.step('live')
        self.delete(2 * DAY)
        self.assertTrue(done.exists(), 'uploaded, but the pointer has not moved past it')
        self.step('live', 2)
        self.assertEqual(self.sent, [line(1)])

        self.restart()
        self.delete(DAY - 60)
        self.assertTrue(done.exists() and empty.exists())
        self.delete(DAY + 60)
        self.assertFalse(done.exists() or empty.exists())
        self.assertTrue(old.exists())

    def test_file_is_kept_if_it_grew_after_uploading(self):
        path = self.file('live', hour(3), line(1))
        self.start({'live': [hour(3), 0]})
        self.step('live', 2)
        with path.open('a') as f:
            f.write(line(2))
        self.delete(2 * DAY)
        self.delete(2 * DAY)
        self.assertTrue(path.exists())

    def test_file_is_kept_if_the_pointer_was_moved_back(self):
        path = self.file('live', hour(3), line(1))
        self.start({'live': [hour(3), 0]})
        self.step('live', 2)
        self.start({'live': [hour(3), 0]})
        self.delete(2 * DAY)
        self.assertTrue(path.exists())

    def test_failed_upload_is_never_deleted(self):
        path = self.file('live', hour(3), line(1))
        self.start({'live': [hour(3), 0]})
        self.write.side_effect = ApiException(status=400)
        with self.assertRaises(RuntimeError):
            self.step('live')
        self.delete(2 * DAY)
        self.assertTrue(path.exists())
        self.assertEqual(self.pointers(), {'live': [hour(3), 0]})

    def test_unusable_database_does_not_stop_uploads(self):
        path = self.file('live', hour(3), line(1))
        self.start({'live': [hour(3), 0]})
        (self.root / 'uploaded.db').write_bytes(b'not a database' * 100)
        self.step('live', 2)
        self.assertEqual(self.pointers(), {'live': [hour(2), 0]})
        self.assertTrue(path.exists())

    def test_hour_is_not_finished_until_the_grace_period_ends(self):
        self.start({'live': [hour(0), 0]})
        over = self.processor._parosProcessor__isHourOver
        start = datetime.datetime(2026, 1, 1, 4)
        for second, expected in ((4, False), (5, True)):
            now = datetime.datetime(2026, 1, 1, 5, 0, second, tzinfo=datetime.UTC)
            with patch('processor.datetime', wraps=datetime) as clock:
                clock.datetime.now.return_value = now
                self.assertEqual(over(start), expected)

    # Removed sensors

    def test_removed_sensor_uploads_remaining_files_before_losing_its_pointer(self):
        first = line(1)
        paths = [self.file('gone', hour(5000), first + line(2)), self.file('gone', hour(3), line(3))]
        self.file('gone', 'notes.txt', 'ignored')
        self.start({'gone': [hour(5000), len(first)], 'live': [hour(0), 0]})
        self.step('gone', 3)
        self.assertEqual(self.sent, [line(2), line(3)])
        self.assertIn('gone', self.pointers())
        self.step('gone')
        self.assertEqual(self.pointers(), {'live': [hour(0), 0]})
        self.assertEqual(self.processor.removed_sensors, [])
        self.delete(DAY + 60)
        self.assertFalse(any(path.exists() for path in paths))

    def test_removed_sensor_gives_up_only_on_bad_files_and_keeps_them(self):
        damaged = self.file('gone', hour(5), 'garbage\n' + line(1))
        rejected = self.file('gone', hour(4), line(2))
        good = self.file('gone', hour(3), line(3))
        self.start({'gone': [hour(5), 0], 'live': [hour(0), 0]})

        def write(bucket, record):
            if record == line(2):
                raise ApiException(status=400)
            self.sent.append(record)
        self.write.side_effect = write
        self.step('gone', 4)
        self.assertEqual(self.sent, [line(3)])
        self.assertEqual(self.pointers(), {'live': [hour(0), 0]})
        self.delete(DAY + 60)
        self.assertTrue(damaged.exists() and rejected.exists())
        self.assertFalse(good.exists())

    def test_removed_sensor_retries_when_influxdb_is_unavailable(self):
        self.file('gone', hour(3), line(1))
        self.start({'gone': [hour(3), 0], 'live': [hour(0), 0]})
        for error in (ConnectionError(), ApiException(status=401), ApiException(status=503)):
            self.write.side_effect = error
            with self.assertRaises(RuntimeError):
                self.step('gone')
            self.assertEqual(self.pointers()['gone'], [hour(3), 0])

    def test_removed_sensor_waits_for_the_current_hour_to_end(self):
        self.file('gone', hour(0), line(1))
        self.start({'gone': [hour(0), 0], 'live': [hour(0), 0]})
        self.step('gone', 3)
        self.assertEqual(self.sent, [line(1)])
        self.assertIn('gone', self.pointers())

    def test_removed_sensor_without_data_is_dropped(self):
        self.start({'gone': [hour(3), 100], 'live': [hour(0), 0]})
        self.step('gone')
        self.assertEqual(self.pointers(), {'live': [hour(0), 0]})

    def test_configured_sensor_still_stops_at_damaged_data(self):
        self.file('live', hour(3), 'garbage\n' + line(1))
        self.start({'live': [hour(3), 0]})
        with self.assertRaises(ValueError):
            self.step('live')
        self.assertEqual(self.pointers(), {'live': [hour(3), 0]})

    def test_loop_handles_removed_sensors_and_deletion(self):
        self.file('gone', hour(3), line(1))
        self.start({'gone': [hour(3), 0], 'live': [hour(0), 0]})
        with (patch.object(parosProcessor, 'LOOP_PERIOD', 0), patch.object(parosProcessor, 'DELETE_AFTER', 0),
              patch.object(parosProcessor, 'DELETE_PERIOD', 0)):
            real, calls = self.processor.deleteUploaded, []

            def stop_after_four():
                real()
                calls.append(1)
                if len(calls) == 4:
                    raise KeyboardInterrupt
            with patch.object(self.processor, 'deleteUploaded', stop_after_four), self.assertRaises(SystemExit):
                self.processor.processorLoop()
        self.assertEqual(self.sent, [line(1)])
        self.assertEqual(self.pointers(), {'live': [hour(0), 0]})
        self.assertEqual(list((self.data / 'gone').iterdir()), [])


if __name__ == '__main__':
    unittest.main()
