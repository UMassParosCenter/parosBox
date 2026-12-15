# RM Young 81000: five-field and UVW output

`Young_81000.py` reads continuous CUSTOM output at 38400 baud, 8N1, with no
flow control. The driver does not change the instrument settings. Confirm the
CUSTOM string and units in the instrument report: width alone cannot identify
the order of the fields.

| CUSTOM selector | InfluxDB field(s), in wire order | Units |
|---|---|---|
| `7` | `speed_3d` | m/s |
| `8` | `azimuth` | degrees |
| `9` | `elevation` | degrees |
| `A` | `speed_of_sound` | m/s |
| `B` | `sonic_temperature` | °C |
| `5` | `u`, `v`, `w` | m/s |

`789AB` sends the first five values. `789AB5` appends all three wind components.
Legacy records omit `u`, `v`, and `w`. The processor forwards named fields, so
no database migration is required. With the manufacturer's standard orientation,
positive `u` is wind from the east, positive `v` from the north, and positive
`w` an updraft. Check the actual mounting before interpreting these geographically.

## Record validation

The driver discards input through the first carriage return at startup and
after a partial or undecodable read. This can cost one sample, but prevents a
fragment from being stored as a complete record. An empty timeout consumes no
bytes and preserves alignment. Both CR and CRLF streams are supported.

The parser accepts only finite values in the configured metric ranges: speed
0–40 m/s, components ±40 m/s, azimuth 0–359.9°, elevation ±90°, speed of sound
300–360 m/s and temperature −50 to 50 °C. The effective elevation range is
±60°. Neither format includes the instrument's acoustic error code. Inspect
the configured handling of invalid measurements separately. Eleven consecutive
failed reads or rejected records cause the sampler to exit for a service restart.

See the [81000 manual](https://www.youngusa.com/wp-content/uploads/2008/01/81000-9028I29.pdf),
especially sections 1, 6.7 and 6.9.

## Update and verify

1. Record the current instrument report, service name, code revision, sample
   rate and latest local and remote timestamps. Keep the existing sensor
   configuration, `.env`, data files and processor checkpoint.
2. Deploy a matching checkout, including `ParosSensor.py`, `ParosSerialSensor.py`
   and `Young_81000.py`. The driver calls the shared `run()` method for shutdown
   and disk sync. Copying it alone onto an older checkout can prevent startup.
3. From the repository root, run the offline tests with the service's Python
   environment (Python 3.11+ with the dependencies from `requirements.txt`):

   ```sh
   python -m unittest discover -s tests -v
   ```

4. Run `systemctl --user restart paros-sampler-<sensor_id>.service` with the
   actual sensor ID. Verify the existing output first. Check the user journal
   for validation errors or restarts.
5. To enable UVW, stop that sampler before opening the serial port. Instrument
   setup pauses measurements. Save the old CUSTOM string, change it to `789AB5`,
   and verify the report, units and rate. Exit to streaming mode, close the
   terminal and start the sampler. No instrument change is needed for `789AB`.
6. Check fresh hourly records and the corresponding InfluxDB timestamps for
   the expected fields, sensor ID and cadence. At 20 Hz, expect about 6,000
   samples over five minutes of steady operation. Allow for upload backlog.

To roll back the instrument, restore the saved CUSTOM string with the sampler
stopped. The current driver accepts both formats. If reverting to a five-field-only
driver, restore `789AB` first and deploy the matching shared modules with it.
