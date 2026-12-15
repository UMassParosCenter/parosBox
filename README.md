# parosBox

Sensor logging, uploads and remote control for Paros Raspberry Pis.

## Deployment Instructions

1. Create an SD card with Raspberry PI Imager loaded with the OS "Raspberry PI OS Lite (64 Bit)" with these options:
    1. Set the hostname to the box name. This is the InfluxDB measurement name.
   2. `Enable SSH`, use password authentication
   3. `Set Username and Password` to `pi` for the User, and (redacted) for the password
   4. `Configure wireless lan` - set this to the credentials for your phone's wireless hotspot. Also set the wireless country. This way you'll be able to make use of your hotspot during setup.
   5. `Set locale settings` always keep keyboard layout on US, but set time zone to wherever the box will be
   6. Uncheck `enable telemetry`
2. Put this SD card into the raspberry PI, connect your laptop to the ethernet port (ensure that your laptop is set to DHCP on that interface, which is the default), and power on the PI
3. After 1-2 mins you should be able to `ssh pi@<hostname>.local` with the password set in 1.(3)
4. For the next few steps the PI needs internet access. Since the ethernet port is full, use your phone's hotspot which you set the credentials for in 1.(4). Keep in mind that you can also change these credentials by running the `sudo raspi-setup` command in the SSH window after the fact.
5. Once you have internet access, run `sudo apt update` and `sudo apt install git python3-serial`. For the MPU9250, also install `python3-rpi.gpio`.
6. Install and connect [Tailscale](https://tailscale.com/download/linux) manually. Confirm `tailscale status` works. Use the Pi's Tailscale address or the local console for the rest of setup; setup blocks new inbound LAN connections.
7. From your home directory, run `git clone https://github.com/UMassParosCenter/parosBox.git parosBox`.
8. Create your environment (this is custom to each deployment)
    1. `cd parosBox` to chdir into that directory
    2. `cp .env.example .env` and then run `nano .env` (or any text editor you want)
    3. Set `PAROS_INFLUXDB_TOKEN` and verify the InfluxDB and data directory settings. The control token is generated automatically.
9. Connect the sensors and run `python3 detect_sensors.py`. For an MPU9250, add `--imu-pin 36` using the actual physical pin wired to the ESP32 mode input.
10. Run `nano .sensors.json` and check the detected drivers, sensor IDs, serial paths and GPIO pin before saving. Correct missing or misidentified devices here.
11. From the repository root, run `./setup.sh --new` as `pi`. This includes a full system package upgrade and calls `sudo` where needed.
12. Copy the **Control URL** and **Token** printed by setup into the central server's settings for this box.

### Sensor discovery

Discovery is a separate step. Setup, the processor and the control API use the Git-ignored `.sensors.json` in the repository root. Every setup option requires a valid inventory before making any changes. Setup never probes devices or generates the file.

Discovery uses system Python with pyserial, before the box's virtual environment is created. Stop samplers using the ports before probing. Examples:

```sh
python3 detect_sensors.py --dry-run
python3 detect_sensors.py --dry-run --imu-pin 36 /dev/ttyUSB0
python3 detect_sensors.py
```

By default the script probes each USB serial device once, preferring `/dev/serial/by-id/`, then `/dev/serial/by-path/`, then `ttyUSB`/`ttyACM` names. Pass specific device paths to limit the scan. `--dry-run` probes hardware and prints JSON without writing a file. It still sends serial queries: after listening for streaming instruments, the script queries a barometer's serial number and briefly starts and stops P4 sampling. An explicit IMU pin also allows the script to select IMU mode and reset an unrecognized ESP32.

| Driver | Identification | ID |
|---|---|---|
| `Paros_600016BIS.py` | Serial reply and pressure-only P4 record | Barometer serial number |
| `Paros_MET5.py` | Serial reply and P4 pressure, humidity and temperature | Barometer serial number |
| `Young_86000.py` | Valid status and XOR checksum | ID in the stream |
| `Young_81000.py` | Valid five- or eight-field CUSTOM record | Assigned |
| `MPU9250.py` | ESP32 timestamp and six IMU values | Assigned |

IDs are strings. Instruments without a reported ID get `"0"` or the next free number. Duplicate reported IDs are rejected. Review the detected list, especially any unrecognized ports. If you use site-specific IDs such as `C2`, edit the file **before starting the services**. For example:

```json
{
  "sensors": [
    {"driver": "Paros_600016BIS.py", "sensor_id": "141906", "args": "/dev/serial/by-id/usb-example-A"},
    {"driver": "Young_81000.py", "sensor_id": "C2", "args": "/dev/serial/by-id/usb-example-B"}
  ]
}
```

### Existing boxes

Preserve the original sensor IDs: each selects an existing data directory, InfluxDB tag and upload checkpoint. From the repository root, copy the box's previous inventory once, if available:

```sh
cp -n "sensor_configs/$(hostname).json" .sensors.json
```

Discovery will not overwrite an existing config. If the old config is unavailable, generate `.sensors.json` and restore the original IDs during review before running setup. For later changes, use `python3 detect_sensors.py --dry-run` and edit `.sensors.json` by hand.

Once any old system-wide Paros units have been removed manually, run this as the account that owns the data (normally `pi`):

```sh
./setup.sh --sensors --processor --control
```

Add `--packages --firewall` if the box also needs Node Exporter and UFW. Use the local console or a Tailscale connection when applying the firewall.

The user services use the existing working directory, hourly files and `pointer.pickle`. After changing the inventory, rerun `./setup.sh --sensors --processor --control` and restart the processor and any already-running samplers whose arguments changed. Disable removed samplers with `systemctl --user disable --now paros-sampler-<id>.service`. The processor finishes uploading a removed sensor's remaining files, then drops its checkpoint. If one of those files contains data that can't be uploaded, the processor logs it, keeps the file and moves on to the next.

The processor deletes each hourly data file 24 hours after it finishes uploading. It tracks finished files in `uploaded.db`, so it never deletes files that were uploaded before this feature existed, were only partly uploaded, or changed size after uploading.

- `--packages` refreshes APT and runs `apt-get dist-upgrade` for all eligible system packages, keeping locally modified configuration files. It then installs the required packages and enables Prometheus Node Exporter. Scrape `http://<tailscale-ip>:9100/metrics` from the tailnet. Reboot manually to load a new kernel.
- `--firewall` (included in `--new`) **resets UFW on every run**, removing all custom rules. It allows incoming traffic on `tailscale0`, denies other incoming connections (including LAN SSH) and routed traffic by default, and allows outgoing traffic.
- `--control` installs dependencies, enables and starts `paros-control.service`, and prints the URL and token. Setup stores the token in `.env` (mode `0600`) and reuses it on subsequent runs. To rotate it, remove the `PAROS_CONTROL_TOKEN` line, rerun `./setup.sh --control`, and replace the token on the central server.

### Managing services

The samplers, processor and control API are systemd **user services** under `~/.config/systemd/user/`. Setup enables lingering so they start at boot and keep running after logout. They run with `NoNewPrivileges=yes`. Normal operation, status queries and restarts use no `sudo`.

```sh
systemctl --user list-units 'paros-*.service' --all
systemctl --user restart paros-sampler-C2.service
systemctl --user restart paros-processor.service
journalctl --user -u paros-control.service
```

The account needs write access to the checkout and data directory, serial device access (normally `dialout`), and GPIO access (`gpio`) for the MPU9250. Check with `id -nG`. If you change group membership, reboot so the lingering user manager picks up the new groups.

Tailscale, UFW and the packaged Node Exporter stay system services. The API reads Node Exporter's status without elevated privileges. If Tailscale is still starting at boot, systemd retries the control service every 10 seconds until the address is available.

### Control API

The API listens on the Pi's Tailscale IPv4 address, port `8080` by default (`PAROS_CONTROL_PORT`). Every request requires `Authorization: Bearer <token>`. Use the printed values as `BOX_URL` and `BOX_TOKEN` on the central server:

```sh
curl -H "Authorization: Bearer $BOX_TOKEN" "$BOX_URL/status"
curl -H "Authorization: Bearer $BOX_TOKEN" "$BOX_URL/samplers/C2/status"
curl -X POST -H "Authorization: Bearer $BOX_TOKEN" "$BOX_URL/samplers/C2/restart"
curl -H "Authorization: Bearer $BOX_TOKEN" "$BOX_URL/processor/status"
```

| Method | Sampler | Processor |
|---|---|---|
| `GET` | `/samplers/{sensor_id}/status` | `/processor/status` |
| `POST` | `/samplers/{sensor_id}/start` | `/processor/start` |
| `POST` | `/samplers/{sensor_id}/stop` | `/processor/stop` |
| `POST` | `/samplers/{sensor_id}/restart` | `/processor/restart` |

`GET /status` returns the hostname, Git revision at control startup (if available), and `services` keyed by systemd unit name. Check `LoadState`, `ActiveState`, `SubState`, `Result` and `NRestarts` for each sampler, the processor, control and Node Exporter.

Individual status requests use the same JSON format with just the requested unit in `services`. Sampler status includes only that sensor's checkpoint. Processor status includes all configured sensors' checkpoints.

`pointers` is a read-only preview of the next upload for each configured sensor, shared with `python processor.py --inspect`. Each entry includes the UTC `hour`, raw byte `offset`, `file_size`, `remaining_bytes` in that hour, `next_offset`, `complete_lines` (up to 600), `skipped_bytes` and a `first` record preview. A sensor's `error` or a top-level `pointer_error` identifies missing or unreadable data. Inspecting status does not upload or advance the checkpoint.

POST requests take no body and return the unit and action result, e.g. `{"unit":"paros-sampler-C2.service","status":"stopped"}`. Stopping a sampler pauses collection for that sensor. Stopping the processor pauses uploads while samplers continue logging locally. A stop does not disable startup at boot. Use `start` or `restart` to resume before then.

Missing or invalid credentials return `401`, unknown samplers return `404`, an incorrect HTTP method returns `405`, and a failed systemd command returns `503`.
