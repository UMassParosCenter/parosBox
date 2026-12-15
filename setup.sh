#!/bin/bash
set -euo pipefail

if (( EUID == 0 )); then
    echo "Run this script as pi, not root. It calls sudo when needed." >&2
    exit 1
fi

packages=0 venv=0 sensors=0 processor=0 control=0 firewall=0
for arg in "$@"; do
    case "$arg" in
        --new) packages=1 venv=1 sensors=1 processor=1 control=1 firewall=1 ;;
        --packages) packages=1 ;;
        --venv) venv=1 ;;
        --sensors) sensors=1 ;;
        --processor) processor=1 ;;
        --control) control=1 ;;
        --firewall) firewall=1 ;;
        *) echo "Unknown option: $arg" >&2; exit 1 ;;
    esac
done

cd "$(dirname "${BASH_SOURCE[0]}")"
root=$PWD
config="sensor_configs/$(hostname).json"
# The service reads these from .env, not from the installer's shell.
unset PAROS_CONTROL_TOKEN PAROS_CONTROL_PORT
# shellcheck source=/dev/null
source .env

if (( firewall || control )); then
    # Do not close off LAN access before the box has a working tailnet route.
    if ! ip link show tailscale0 >/dev/null || ! address=$(tailscale ip -4) || [[ -z $address ]]; then
        echo "Connect this box to Tailscale before running setup." >&2
        exit 1
    fi
    if (( firewall )) && [[ -n ${SSH_CONNECTION:-} ]]; then
        client=${SSH_CONNECTION%% *}
        if ! ip route get "$client" | grep -qw tailscale0; then
            echo "Reconnect over Tailscale or use the local console before enabling UFW." >&2
            exit 1
        fi
    fi
fi

if (( packages || firewall )); then
    sudo apt-get -o APT::Update::Error-Mode=any update
    if (( packages )); then
        # Include kernel and dependency changes while keeping local config files.
        sudo env DEBIAN_FRONTEND=noninteractive apt-get -y \
            -o Dpkg::Options::=--force-confold dist-upgrade
    fi
    sudo apt-get install -y ufw jq
fi
if (( packages )); then
    sudo apt-get install -y python3-venv python3-dev git dbus-user-session
    mkdir -p "$PAROS_DATA_LOCATION"
fi

if (( firewall )); then
    tailscale status --json | jq -e '.BackendState == "Running"' >/dev/null
    sudo systemctl enable --now tailscaled.service
    sudo sed -i 's/^IPV6=no$/IPV6=yes/' /etc/default/ufw
    sudo ufw default deny incoming
    sudo ufw default allow outgoing
    # Put both rules before any older per-port exceptions, on IPv4 and IPv6.
    # UFW skips duplicates rather than moving them when prepending.
    sudo ufw delete deny in from any to any
    sudo ufw prepend deny in from any to any
    sudo ufw delete allow in on tailscale0
    sudo ufw prepend allow in on tailscale0
    sudo ufw --force enable
    sudo systemctl enable ufw.service
fi

if (( packages )); then
    sudo apt-get install -y prometheus-node-exporter
    sudo systemctl enable --now prometheus-node-exporter.service
fi

if (( venv || control )); then
    if (( venv )) || [[ ! -x $PAROS_VENV_LOCATION/bin/python ]]; then
        python3 -m venv "$PAROS_VENV_LOCATION"
    fi
    "$PAROS_VENV_LOCATION/bin/python" -m pip install -r requirements.txt
fi

if (( sensors || control )); then
    jq -e '.sensors | type == "array" and all(.[];
        (.sensor_id | test("^[A-Za-z0-9][A-Za-z0-9_.-]*\\z")) and
        (.driver | test("^[A-Za-z0-9_]+\\.py\\z")) and
        (.args | type == "string" and (test("[\r\n]") | not)))' "$config" >/dev/null
    mapfile -t rows < <(jq -c '.sensors[]' "$config")
fi

unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
if (( sensors || processor || control )); then
    # Keep the user's manager running at boot and after the last logout.
    if [[ $(loginctl show-user "$UID" -p Linger --value) != yes ]]; then
        sudo loginctl enable-linger "$(id -un)"
    fi
    export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$UID}"
    if [[ ! -S $XDG_RUNTIME_DIR/systemd/private ]]; then
        sudo systemctl start "user@$UID.service"
    fi
    mkdir -p "$unit_dir"
fi

install_daemon() {
    local unit=$1 cmd=$2
    cat >"$unit_dir/$unit" <<EOF
[Unit]
Description=$unit

[Service]
Type=exec
NoNewPrivileges=yes
WorkingDirectory=$root
ExecStart="$PAROS_VENV_LOCATION/bin/python" $cmd
Restart=always
RestartSec=10

[Install]
WantedBy=default.target
EOF
}

data_units=()
if (( sensors )); then
    for row in "${rows[@]}"; do
        sensor_id=$(jq -r '.sensor_id' <<<"$row")
        unit="paros-sampler-$sensor_id.service"
        driver=$(jq -r '.driver' <<<"$row")
        args=$(jq -r '.args' <<<"$row")
        install_daemon "$unit" "paros_sensors/$driver $sensor_id $args"
        data_units+=("$unit")
    done
fi

if (( processor )); then
    install_daemon paros-processor.service processor.py
    data_units+=(paros-processor.service)
fi

if (( control )); then
    chmod 600 .env
    if [[ -z ${PAROS_CONTROL_TOKEN:-} ]]; then
        PAROS_CONTROL_TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
        sed -i '/^PAROS_CONTROL_TOKEN=/d' .env
        printf '\nPAROS_CONTROL_TOKEN="%s"\n' "$PAROS_CONTROL_TOKEN" >>.env
    fi
    install_daemon paros-control.service control.py
fi

if (( sensors || processor || control )); then
    systemctl --user daemon-reload
    if (( ${#data_units[@]} )); then
        systemctl --user enable --now "${data_units[@]}"
    fi
fi
if (( control )); then
    systemctl --user enable paros-control.service
    systemctl --user restart paros-control.service
    printf '\nCopy these values to the central server:\nControl URL: http://%s:%s\nToken: %s\n' \
        "$address" "${PAROS_CONTROL_PORT:-8080}" "$PAROS_CONTROL_TOKEN"
fi
