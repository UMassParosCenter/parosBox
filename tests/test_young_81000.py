"""Offline regression tests: real InfluxDB serialization, mocked serial input."""
from contextlib import closing
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / 'paros_sensors'))
from Young_81000 import LEGACY_COLUMNS, UVW_COLUMNS, Young_81000, parse_sample
from ParosSerialSensor import ParosSerialSensor
from ParosSensor import ParosSensor

LEGACY = '5.00 36.9 0.0 343.20 20.10\r'
EXTENDED = '5.00 36.9 0.0 343.20 20.10 -3.00 +4.00 -0.00\r'


class SonicTests(unittest.TestCase):
    def test_legacy_has_no_fabricated_components(self):
        self.assertEqual(parse_sample(LEGACY), dict(zip(LEGACY_COLUMNS, (5., 36.9, 0., 343.2, 20.1))))

    def test_extended_order_and_signed_components(self):
        self.assertEqual(parse_sample(EXTENDED), dict(zip(UVW_COLUMNS, (5., 36.9, 0., 343.2, 20.1, -3., 4., -0.))))

    def test_whitespace_and_crlf_residue(self):
        self.assertEqual(parse_sample('\n\t  ' + EXTENDED.replace(' ', '  \t')), parse_sample(EXTENDED))

    def test_wrong_widths(self):
        for count in (0, 1, 4, 6, 7, 9, 10):
            with self.subTest(count=count), self.assertRaises(ValueError):
                parse_sample(' '.join(['1'] * count) + '\r')

    def test_bad_numbers_in_every_column(self):
        for column in range(8):
            for bad in ('nan', 'NaN', 'inf', '-inf', '1e999', '***', 'ERR'):
                parts = EXTENDED.split()
                parts[column] = bad
                with self.subTest(column=column, bad=bad), self.assertRaises(ValueError):
                    parse_sample(' '.join(parts) + '\r')

    def test_timeouts_and_truncated_records(self):
        for line in (None, '', '\r', LEGACY[:-1], EXTENDED[:-1], LEGACY.rstrip('\r') + '\n'):
            with self.subTest(line=line), self.assertRaises(ValueError):
                parse_sample(line)

    def test_unphysical_records_are_rejected(self):
        for line in (
            '343.20 20.10 -3.00 +4.00 -0.00\r',  # last five values of EXTENDED
            '-1 36.9 0 343 20\r',
            '5 360 0 343 20\r',
            '5 36.9 -91 343 20\r',
            '5 36.9 0 4 20\r',
            '5 36.9 0 343 999\r',
            '5 36.9 0 343 20 0 -41 0\r',
            '5 36.9\r0 343 20\r',
        ):
            with self.subTest(line=line), self.assertRaises(ValueError):
                parse_sample(line)

    def test_metric_range_boundaries(self):
        self.assertEqual(parse_sample('0 0 -90 300 -50\r')['sonic_temperature'], -50)
        self.assertEqual(parse_sample('40 359.9 0 360 50 0 40 0\r')['v'], 40)

    def test_menu_text_and_polled_prefix_rejected(self):
        for line in ('COMMANDS (VERSION 7.0.01)\r', '789AB5\r', 'A ' + EXTENDED):
            with self.subTest(line=line), self.assertRaises(ValueError):
                parse_sample(line)

    def run_stream(self, records):
        sensor = Young_81000.__new__(Young_81000)
        sensor.box_id = 'offline-test'
        with patch.object(ParosSerialSensor, 'readSerial', side_effect=records + [KeyboardInterrupt]) as reader, \
             patch.object(ParosSensor, 'addSample') as writer:
            with self.assertRaises(SystemExit) as stopped:
                sensor.samplingLoop()
            self.assertEqual(stopped.exception.code, 0)
            self.assertTrue(all(call.args == (b'\r',) for call in reader.call_args_list))
            return [call.args[1].to_line_protocol() for call in writer.call_args_list]

    def test_rollout_and_rollback_have_no_stale_uvw(self):
        points = self.run_stream(['\r', LEGACY, EXTENDED, LEGACY])
        self.assertEqual(len(points), 3)
        for point in (points[0], points[2]):
            self.assertNotIn(',u=', point)
        self.assertIn(',u=-3', points[1])
        self.assertIn(',v=4', points[1])
        self.assertIn(',w=-0', points[1])
        self.assertIn('sonic_temperature=20.1', points[1])

    def test_startup_waits_for_boundary_even_if_first_read_looks_valid(self):
        # Starting midway through "15.00" can leave a plausible "5.00".
        points = self.run_stream([LEGACY, '\n' + EXTENDED])
        self.assertEqual(len(points), 1)
        self.assertIn(',u=-3', points[0])

    def test_timeout_does_not_turn_uvw_tail_into_legacy_sample(self):
        points = self.run_stream(['\r', '5.00 36.9 0.0 ', '343.20 20.10 -3.00 +4.00 -0.00\r', EXTENDED])
        self.assertEqual(len(points), 1)
        self.assertIn(',u=-3', points[0])

    def test_resync_discards_plausible_suffix_after_partial_or_undecodable_read(self):
        for fragment in ('1', None):
            with self.subTest(fragment=fragment):
                points = self.run_stream(['\r', fragment, '', LEGACY, EXTENDED])
                self.assertEqual(len(points), 1)
                self.assertIn(',u=-3', points[0])

    def test_invalid_records_are_skipped_and_good_record_resets_failures(self):
        records = ['\r'] + [''] * 10 + [EXTENDED] + ['bad\r'] * 10 + [LEGACY]
        self.assertEqual(len(self.run_stream(records)), 2)

    def test_eleven_consecutive_failures_exit(self):
        sensor = Young_81000.__new__(Young_81000)
        with patch.object(ParosSerialSensor, 'readSerial', return_value=None), \
             patch.object(ParosSensor, 'addSample') as writer:
            with self.assertRaises(SystemExit) as stopped:
                sensor.samplingLoop()
            self.assertEqual(stopped.exception.code, 1)
            writer.assert_not_called()

    def test_serial_settings_and_no_configuration_writes(self):
        with tempfile.TemporaryDirectory() as data, patch('ParosSerialSensor.serial.Serial') as serial_class:
            serial_class.return_value.isOpen.return_value = False
            Young_81000('offline-test', 'sonic', data, '/dev/fake-sonic')
            port = serial_class.return_value
            self.assertEqual((port.baudrate, port.bytesize, port.parity, port.stopbits), (38400, 8, 'N', 1))
            port.write.assert_not_called()

    def test_real_local_file_contains_named_fields_and_metadata(self):
        import influxdb_client
        with tempfile.TemporaryDirectory() as data, closing(ParosSensor('offline-test', 'sonic', data)) as sensor:
            point = influxdb_client.Point('offline-test')
            for name, value in parse_sample(EXTENDED).items():
                point.field(name, value)
            sensor.addSample(point)
            files = list((pathlib.Path(data) / 'sonic').iterdir())
            self.assertEqual(len(files), 1)
            record = files[0].read_text()
            self.assertTrue(record.startswith('offline-test,id=sonic '))
            for name in UVW_COLUMNS:
                self.assertIn(name + '=', record)
            self.assertTrue(record.split()[-1].isdigit())


if __name__ == '__main__':
    unittest.main()
