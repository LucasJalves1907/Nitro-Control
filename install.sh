#!/bin/bash
# Nitro Control installer for the Acer Nitro ANV15-52.
# Installs the app, the background service and the top-bar icon.
#   sudo ./install.sh                  install the app and turn on performance modes
#   sudo ./install.sh --fan-control    test fan control, and keep it on only if the test passes
#   sudo ./install.sh --no-fan-control turn fan control off again
#   sudo ./install.sh --battery        add the battery settings (80% limit, calibration)
#   sudo ./install.sh --no-battery     remove the battery settings driver
#   sudo ./install.sh --uninstall      remove everything and undo the driver settings
set -euo pipefail
if [ "$EUID" -ne 0 ]; then echo "Please run with sudo: sudo $0 $*"; exit 1; fi
DIR="$(cd "$(dirname "$0")" && pwd)"
CONF=/etc/modprobe.d/nitro-control.conf
BASE_OPTS="predator_v4=1"
# Capabilities this laptop already uses (wireless, bluetooth, function mode,
# performance modes, sensors) plus fan control (ACER_CAP_PWM, bit 12) = 0x1C26.
FAN_OPTS="$BASE_OPTS force_caps=7206"

reload_driver() {   # extra module options, if any, in "$@"
  modprobe -r acer_wmi 2>/dev/null || { echo "Couldn't unload the Acer driver right now. Reboot to apply."; return 1; }
  modprobe acer_wmi "$@" || return 1
  # The service keeps the driver's files open: give it the new ones.
  systemctl try-restart nitro-control.service 2>/dev/null || true
}

acer_hwmon() {
  for h in /sys/class/hwmon/hwmon*; do
    [ "$(cat "$h/name" 2>/dev/null)" = acer ] && { echo "$h"; return 0; }
  done
  return 1
}

profile_dir() {
  for d in /sys/class/platform-profile/*/; do
    [ -r "$d/name" ] && grep -q acer "$d/name" && { echo "$d"; return 0; }
  done
  return 1
}

LIB=/usr/local/lib/nitro-control
# A copy of this folder, so the app's Repair and Uninstall buttons work later.
SRC=/usr/local/share/nitro-control/src

install_files() {
  # Top-bar icon library (from Ubuntu's own repositories).
  if ! python3 -c "import gi; gi.require_version('AyatanaAppIndicator3','0.1')" 2>/dev/null; then
    echo "Installing the top-bar icon library..."
    apt-get install -y gir1.2-ayatanaappindicator3-0.1 >/dev/null || echo "  Couldn't install it; the top-bar menu won't show."
  fi
  install -d "$LIB"
  for f in nitrocore.py app.py helper.py daemon.py tray.py admin.py; do
    install -m "$([ "$f" = nitrocore.py ] && echo 644 || echo 755)" "$DIR/$f" "$LIB/$f"
  done
  ln -sf "$LIB/app.py" /usr/local/bin/nitro-control
  if [ "$DIR" != "$SRC" ]; then
    rm -rf "$SRC"; install -d "$SRC"
    cp -r "$DIR"/. "$SRC"/
    rm -rf "$SRC/__pycache__"
    chmod -R u=rwX,go=rX "$SRC"; chown -R root:root "$SRC"
  fi
  # Files from the first version of Nitro Control.
  rm -f /usr/local/libexec/nitro-control-helper
  install -Dm644 "$DIR/io.github.nitrocontrol.policy" /usr/share/polkit-1/actions/io.github.nitrocontrol.policy
  install -Dm644 "$DIR/nitro-control.desktop" /usr/share/applications/nitro-control.desktop
  install -Dm644 "$DIR/nitro-control-tray.desktop" /etc/xdg/autostart/nitro-control-tray.desktop
  install -Dm644 "$DIR/nitro-control.service" /etc/systemd/system/nitro-control.service
  systemctl daemon-reload
  systemctl enable nitro-control.service >/dev/null 2>&1
  systemctl restart nitro-control.service
}

# NVIDIA Dynamic Boost: lets the GPU use up to its full power (75 W on the
# RTX 4060 instead of 60 W) when the CPU has power to spare. The driver ships
# the service file only as documentation, so it never runs unless installed.
POWERD_UNIT=/etc/systemd/system/nvidia-powerd.service
POWERD_MARK="# Installed by Nitro Control"
POWERD_DBUS=/etc/dbus-1/system.d/nvidia-powerd-nitro-control.conf
gpu_boost_on() {
  [ -x /usr/bin/nvidia-powerd ] || return 0
  if [ ! -e "$POWERD_UNIT" ] && [ ! -e /lib/systemd/system/nvidia-powerd.service ] \
     && [ ! -e /usr/lib/systemd/system/nvidia-powerd.service ]; then
    src=$(ls /usr/share/doc/nvidia-kernel-common-*/nvidia-powerd.service 2>/dev/null | sort -V | tail -1)
    [ -n "$src" ] || return 0
    { echo "$POWERD_MARK"; cat "$src"; } > "$POWERD_UNIT"
    systemctl daemon-reload
  fi
  # nvidia-powerd also needs to own its D-Bus name, which the driver package
  # doesn't allow either.
  if head -1 "$POWERD_UNIT" 2>/dev/null | grep -qx "$POWERD_MARK" && [ ! -e "$POWERD_DBUS" ]; then
    cat > "$POWERD_DBUS" <<'XML'
<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-BUS Bus Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">
<!-- Installed by Nitro Control, for NVIDIA Dynamic Boost (nvidia-powerd) -->
<busconfig>
  <policy user="root">
    <allow own="nvidia.powerd.server"/>
    <allow send_destination="nvidia.powerd.server"/>
    <allow receive_sender="nvidia.powerd.server"/>
  </policy>
  <policy context="default">
    <allow send_destination="nvidia.powerd.server"/>
    <allow receive_sender="nvidia.powerd.server"/>
  </policy>
</busconfig>
XML
    systemctl reload dbus 2>/dev/null || true
    systemctl restart nvidia-powerd.service 2>/dev/null || true
  fi
  systemctl enable --now nvidia-powerd.service >/dev/null 2>&1 || true
  sleep 2
  if systemctl is-active --quiet nvidia-powerd.service; then
    echo "NVIDIA Dynamic Boost is on: GPU power up to $(nvidia-smi --query-gpu=power.max_limit --format=csv,noheader 2>/dev/null)."
  else
    echo "NVIDIA Dynamic Boost isn't supported by this laptop; turned it off again."
    systemctl disable --now nvidia-powerd.service >/dev/null 2>&1 || true
  fi
}
gpu_boost_off() {
  if head -1 "$POWERD_UNIT" 2>/dev/null | grep -qx "$POWERD_MARK"; then
    systemctl disable --now nvidia-powerd.service >/dev/null 2>&1 || true
    rm -f "$POWERD_UNIT" "$POWERD_DBUS"
    systemctl reload dbus 2>/dev/null || true
    systemctl daemon-reload
  fi
}

# A mode the firmware refused once is never tried again, so check again at each
# install (on the charger, where every mode should be allowed).
retest_refused_modes() {
  local d f=/var/lib/nitro-control/refused-modes.json was
  d=$(profile_dir) || return 0
  [ -s "$f" ] && grep -q performance "$f" || return 0
  grep -qx 1 /sys/class/power_supply/A*/online 2>/dev/null || return 0
  was=$(cat "$d/profile")
  if echo performance > "$d/profile" 2>/dev/null; then
    echo "[]" > "$f"
    echo "Turbo works now: it's back in the list of modes."
  else
    echo "Turbo: the firmware still refuses it (this laptop's top mode is Performance)."
  fi
  echo "$was" > "$d/profile" 2>/dev/null || true
}

BAT_NAME=acer-wmi-battery
BAT_VER=$(sed -n 's/^PACKAGE_VERSION="\(.*\)"/\1/p' "$DIR/battery-driver/dkms.conf")
BAT_SYS=/sys/bus/wmi/drivers/acer-wmi-battery

remove_battery_driver() {
  modprobe -r acer_wmi_battery 2>/dev/null || true
  rm -f /etc/modules-load.d/nitro-control-battery.conf
  for v in $(dkms status "$BAT_NAME" 2>/dev/null | sed -n 's/^[^/]*\/\([^,:]*\).*/\1/p' | sort -u); do
    dkms remove "$BAT_NAME/$v" --all >/dev/null 2>&1 || true
    rm -rf "/usr/src/$BAT_NAME-$v"
  done
}

case "${1:-}" in
  --battery)
    install_files
    command -v dkms >/dev/null || { echo "dkms is missing. Install it with: sudo apt install dkms"; exit 1; }
    [ -d "/lib/modules/$(uname -r)/build" ] || { echo "Kernel headers are missing. Install them with: sudo apt install linux-headers-$(uname -r)"; exit 1; }
    remove_battery_driver
    echo "Building the battery driver (about a minute)..."
    rm -rf "/usr/src/$BAT_NAME-$BAT_VER"
    cp -r "$DIR/battery-driver" "/usr/src/$BAT_NAME-$BAT_VER"
    if ! dkms install "$BAT_NAME/$BAT_VER" >/tmp/nitro-control-dkms.log 2>&1; then
      echo "Building failed. Details: /tmp/nitro-control-dkms.log"; remove_battery_driver; exit 1
    fi
    if ! modprobe acer_wmi_battery; then
      echo "The battery driver wouldn't load on this laptop. Removing it."; remove_battery_driver; exit 1
    fi
    h=$(cat "$BAT_SYS/health_mode" 2>/dev/null || echo -1)
    c=$(cat "$BAT_SYS/calibration_mode" 2>/dev/null || echo -1)
    if [ "$h" = -1 ] && [ "$c" = -1 ]; then
      echo "This laptop doesn't offer the battery settings. Removing the driver."; remove_battery_driver; exit 1
    fi
    echo acer_wmi_battery > /etc/modules-load.d/nitro-control-battery.conf
    echo "Battery settings are on."
    [ "$h" != -1 ] && echo "  80% charge limit: $([ "$h" = 1 ] && echo on || echo off)"
    [ "$c" != -1 ] && echo "  Calibration: available$([ "$c" = 1 ] && echo ', running now')"
    t=$(cat "$BAT_SYS/temperature" 2>/dev/null || true)
    [ -n "$t" ] && echo "  Battery temperature: $((t / 1000)) C"
    exit 0 ;;

  --no-battery)
    remove_battery_driver
    echo "Battery settings driver removed. The charge limit stays as it was last set."
    exit 0 ;;

  --uninstall)
    if [ -x "$LIB/helper.py" ]; then
      # Undo custom power limits and fixed fan speeds before the service goes away.
      "$LIB/helper.py" settings '{"power_limits": {"enabled": false}}' 2>/dev/null || true
      "$LIB/helper.py" fan both auto 2>/dev/null || true
      sleep 3
    fi
    systemctl disable --now nitro-control.service 2>/dev/null || true
    pkill -f "$LIB/tray.py" 2>/dev/null || true   # it puts the refresh rate and notifications back
    remove_battery_driver
    gpu_boost_off
    rm -rf "$LIB" /etc/nitro-control /var/lib/nitro-control /usr/local/share/nitro-control
    rm -f /usr/local/bin/nitro-control /usr/local/libexec/nitro-control-helper \
          /usr/share/polkit-1/actions/io.github.nitrocontrol.policy \
          /usr/share/applications/nitro-control.desktop \
          /etc/xdg/autostart/nitro-control-tray.desktop \
          /etc/systemd/system/nitro-control.service "$CONF"
    systemctl daemon-reload
    reload_driver && echo "Reloaded the Acer driver with default settings."
    echo "Nitro Control removed."
    exit 0 ;;

  --no-fan-control)
    echo "options acer_wmi $BASE_OPTS" > "$CONF"
    reload_driver && echo "Fan control turned off. Fans are back under automatic control."
    exit 0 ;;

  --fan-control)
    install_files
    echo "Testing fan control (takes about 15 seconds)..."
    if ! reload_driver predator_v4=1 force_caps=7206; then exit 1; fi
    sleep 1
    h=$(acer_hwmon) || { echo "Sensors missing after reload. Undoing."; reload_driver; exit 1; }
    ok=1
    [ -e "$h/pwm1_enable" ] && [ -e "$h/pwm2_enable" ] || { echo "The driver didn't offer fan controls."; ok=0; }
    profile_dir >/dev/null || { echo "Performance modes disappeared."; ok=0; }
    [ -e /sys/devices/platform/acer-wmi/rfkill ] || { echo "Wi-Fi/Bluetooth switches disappeared."; ok=0; }
    if [ $ok = 1 ]; then
      before1=$(cat "$h/fan1_input"); before2=$(cat "$h/fan2_input")
      echo "  Fans now: CPU $before1 RPM, GPU $before2 RPM. Setting both to Max..."
      echo 0 > "$h/pwm1_enable" && echo 0 > "$h/pwm2_enable" || ok=0
      sleep 8
      max1=$(cat "$h/fan1_input"); max2=$(cat "$h/fan2_input")
      echo "  At Max:   CPU $max1 RPM, GPU $max2 RPM. Back to Auto..."
      echo 2 > "$h/pwm1_enable" || true; echo 2 > "$h/pwm2_enable" || true
      sleep 1
      m1=$(cat "$h/pwm1_enable"); m2=$(cat "$h/pwm2_enable")
      if [ "$max1" -lt $((before1 + 500)) ] || [ "$max2" -lt $((before2 + 500)) ]; then
        echo "The fans didn't speed up when asked."; ok=0
      fi
      if [ "$m1" != 2 ] || [ "$m2" != 2 ]; then
        echo "The fans didn't go back to Auto when asked."; ok=0
      fi
    fi
    if [ $ok = 1 ]; then
      echo "options acer_wmi $FAN_OPTS" > "$CONF"
      echo "Test passed. Fan control is on and will stay on after reboots."
    else
      echo "Test failed. Fan control stays off; putting the driver back as it was."
      echo "options acer_wmi $BASE_OPTS" > "$CONF"
      reload_driver || true
      exit 1
    fi
    exit 0 ;;

  "")
    install_files
    # Keep fan control on if it was turned on before.
    grep -q force_caps "$CONF" 2>/dev/null || echo "options acer_wmi $BASE_OPTS" > "$CONF"
    reload_driver && echo "Reloaded the Acer driver."
    if d=$(profile_dir); then
      echo "Performance modes enabled. Available: $(cat "$d/choices")"
      retest_refused_modes
    else
      echo "Installed, but Acer performance modes didn't appear yet. Try rebooting."
    fi
    gpu_boost_on
    systemctl is-active --quiet nitro-control.service && echo "Background service is running."
    echo "Open 'Nitro Control' from your app menu, or run: nitro-control"
    echo "The top-bar icon starts with the app, and at every login."
    exit 0 ;;

  *) echo "Unknown option: $1"; exit 2 ;;
esac
