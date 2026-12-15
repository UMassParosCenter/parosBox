"""Exercise the MET5 service entry point with a simulated serial port."""
import os
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest.mock import patch

DRIVER = Path(__file__).resolve().parents[1] / 'paros_sensors' / 'Paros_MET5.py'
sys.path.insert(0, str(DRIVER.parent))


class Met5Tests(unittest.TestCase):
    def test_split_temperature_is_dropped_and_shutdown_syncs_complete_samples(self):
        prefix = b'*0001V,09/28/26 18:02:51.002000,1013.5,42.2,'
        samples = iter([
            prefix + b'21', b'.75\r\n',  # timeout inside a valid number
            prefix + b'22\r', b'\n',     # timeout between CR and LF
            prefix + b'23.25\r\n',
            prefix + b'24.5\n',
        ])

        def read_line():
            command = port.write.call_args.args[0]
            if command == b'*0100SN\r\n':
                return b'*0001SN=12345\r\n'
            if command.startswith(b'*0100EW*0100GR='):
                return b'*0001GR=' + command.split(b'=', 1)[1]
            self.assertEqual(command, b'*0100P4\r\n')
            try:
                return next(samples)
            except StopIteration:
                raise KeyboardInterrupt

        with (
            tempfile.TemporaryDirectory() as data,
            patch.dict(os.environ, {'PAROS_DATA_LOCATION': data}),
            patch.object(sys, 'argv', [str(DRIVER), '12345', '/dev/fake-met5']),
            patch('dotenv.load_dotenv'),
            patch('socket.gethostname', return_value='offline-test'),
            patch('serial.Serial') as serial_class,
            patch('os.fdatasync', create=True, side_effect=os.fsync) as sync,
        ):
            port = serial_class.return_value
            port.isOpen.return_value = False
            port.readline.side_effect = read_line
            with self.assertRaises(SystemExit) as stopped:
                runpy.run_path(str(DRIVER), run_name='__main__')
            self.assertEqual(stopped.exception.code, 0)
            port.close.assert_called_once()
            sync.assert_called()
            lines = [line for f in sorted((Path(data) / '12345').iterdir()) for line in f.read_text().splitlines()]
            self.assertEqual(len(lines), 2)
            self.assertIn('air_temperature=23.25,', lines[0])
            self.assertIn('air_temperature=24.5,', lines[1])
