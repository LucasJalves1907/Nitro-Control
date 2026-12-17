#!/usr/bin/python3
"""Nitro Control top-bar icon. Runs in your desktop session (started at login).

  - quick menu: performance mode, fans, presets, auto-switch, fan cleaning,
    microphone and webcam
  - screen refresh rate: 60 Hz for battery saver, highest/60 Hz for presets
  - Do Not Disturb while a game runs (if turned on)
  - notifications: running hot, slowing down from heat, dusty fans,
    battery reached its charge limit, battery low
"""

import json
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import nitrocore as nc  # noqa: E402

import gi  # noqa: E402

gi.require_version("Gtk", "3.0")
from gi.repository import GLib, Gtk  # noqa: E402

try:
    gi.require_version("AyatanaAppIndicator3", "0.1")
    from gi.repository import AyatanaAppIndicator3 as AppIndicator  # noqa: E402
except (ValueError, ImportError):
    AppIndicator = None
try:
    gi.require_version("Notify", "0.7")
    from gi.repository import Notify  # noqa: E402
except (ValueError, ImportError):
    Notify = None

HELPER = os.environ.get("NITRO_HELPER", "/usr/local/lib/nitro-control/helper.py")
APP = os.environ.get("NITRO_APP", "nitro-control")
HOT_COOLDOWN = 300
THROTTLE_COOLDOWN = 900
DUST_EVERY = 7 * 86400
MODE_ICONS = {"low-power": "power-profile-power-saver-symbolic", "quiet": "weather-clear-night-symbolic",
              "balanced": "power-profile-balanced-symbolic",
              "balanced-performance": "power-profile-performance-symbolic",
              "performance": "speedometer-symbolic"}


def run_helper(*args):
    cmd = [HELPER, *args] if os.environ.get("NITRO_NO_PKEXEC") else ["pkexec", HELPER, *args]
    subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def run(cmd):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
        return r.stdout if r.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def notify(title, body, icon="dialog-warning-symbolic"):
    if Notify:
        Notify.Notification.new(title, body, icon).show()


# ---------------------------------------------------------------- microphone

def mic_muted():
    out = run(["wpctl", "get-volume", "@DEFAULT_AUDIO_SOURCE@"])
    return None if out is None else "MUTED" in out


def set_mic_muted(muted):
    run(["wpctl", "set-mute", "@DEFAULT_AUDIO_SOURCE@", "1" if muted else "0"])


# ---------------------------------------------------------------- refresh rate

def laptop_panel():
    """(output, resolution, [rates], current rate) for the built-in screen, or None."""
    if os.environ.get("XDG_SESSION_TYPE", "x11") != "x11":
        return None
    out = run(["xrandr", "--query"])
    if not out:
        return None
    output = None
    for line in out.splitlines():
        if not line.startswith((" ", "\t")):
            parts = line.split()
            output = parts[0] if len(parts) > 1 and parts[1] == "connected" and \
                parts[0].startswith(("eDP", "LVDS", "DSI")) else None
        elif output and "*" in line:
            fields = line.split()
            rates, current = [], None
            for tok in fields[1:]:
                try:
                    r = float(tok.rstrip("*+"))
                except ValueError:
                    continue
                rates.append(r)
                if "*" in tok:
                    current = r
            if rates and current:
                return output, fields[0], rates, current
    return None


def set_rate(panel, rate):
    output, res, _, _ = panel
    run(["xrandr", "--output", output, "--mode", res, "--rate", f"{rate:.2f}"])


def wanted_refresh(cfg, ac):
    """None (leave it), "low" or "max"."""
    p = nc.active_preset(cfg)
    if p and p["refresh"] != "none":
        return p["refresh"]
    s = cfg["battery_saver"]
    if not p and s["enabled"] and s["low_refresh"] and ac is False:
        return "low"
    return None


class RefreshManager:
    """Changes the rate only when the wanted state changes, so it never fights you."""

    def __init__(self):
        self.applied = None
        self.saved = None

    def update(self, cfg, ac):
        want = wanted_refresh(cfg, ac)
        if want == self.applied:
            return
        panel = laptop_panel()
        if not panel:
            return
        rates, current = panel[2], panel[3]
        if self.applied is None:
            self.saved = current
        if want == "low":
            near60 = [r for r in rates if 59 <= r <= 61]
            set_rate(panel, near60[0] if near60 else min(rates))
        elif want == "max":
            set_rate(panel, max(rates))
        elif self.saved:
            set_rate(panel, self.saved)
        self.applied = want

    def restore(self):
        if self.applied and self.saved:
            panel = laptop_panel()
            if panel:
                set_rate(panel, self.saved)
        self.applied = None


class DndManager:
    """Do Not Disturb (no notification pop-ups) while a game runs."""

    KEY = ["org.gnome.desktop.notifications", "show-banners"]

    def __init__(self):
        self.saved = None

    def update(self, cfg, state):
        p = nc.active_preset(cfg)
        gaming = bool(state and state.get("game")) or bool(p and p["name"].lower() == "gaming")
        want = cfg["dnd_gaming"] and gaming
        if want and self.saved is None:
            self.saved = (run(["gsettings", "get", *self.KEY]) or "true").strip()
            run(["gsettings", "set", *self.KEY, "false"])
        elif not want and self.saved is not None:
            run(["gsettings", "set", *self.KEY, self.saved])
            self.saved = None

    def restore(self):
        if self.saved is not None:
            run(["gsettings", "set", *self.KEY, self.saved])
            self.saved = None


class Alerts:
    def __init__(self):
        self.last_hot = 0
        self.last_throttle = 0
        self.full_sent = False
        self.low_sent = False

    def update(self, cfg, state, cpu, gpu):
        a = cfg["alerts"]
        now = time.time()
        if a["enabled"]:
            hot = [(n, v) for n, v in (("CPU", cpu), ("GPU", gpu))
                   if v is not None and v >= a["threshold"] * 1000]
            if hot and now - self.last_hot > HOT_COOLDOWN:
                self.last_hot = now
                notify("Your laptop is running hot",
                       ", ".join(f"{n} {v // 1000} °C" for n, v in hot) +
                       ". Check that the air vents aren't blocked, or switch to Max fans.")
        if a["throttle"] and state and now - self.last_throttle > THROTTLE_COOLDOWN:
            parts = []
            if state.get("cpu_throttling"):
                parts.append("the CPU is slowing down because it's too hot")
            if state.get("gpu_throttling"):
                parts.append(f"the GPU is slowing down ({state['gpu_throttling']})")
            if parts:
                self.last_throttle = now
                notify("Your laptop is holding back", "Right now " + " and ".join(parts) +
                       ". More cooling (Max fans, a stand, clean vents) gives you that speed back.")
        if a["dust"] and state and state.get("dust_rise_pct"):
            ui = nc.load_ui()
            if now - ui["dust_notified"] > DUST_EVERY:
                ui["dust_notified"] = now
                nc.save_ui(ui)
                notify("Time to clean the fans?",
                       f"Your fans now spin about {state['dust_rise_pct']}% faster than they used to at "
                       "the same temperature. That usually means dust. Try Fan cleaning in Nitro Control, "
                       "or blow out the vents with compressed air.", "weather-windy-symbolic")
        self.charge(cfg)

    def charge(self, cfg):
        c = cfg["charge_alerts"]
        bat = nc.battery_info()
        if not c["enabled"] or not bat or bat["capacity"] is None:
            return
        cap, status = bat["capacity"], bat["status"]
        limit_on = nc.read(nc.ROOT + "/sys/bus/wmi/drivers/acer-wmi-battery/health_mode") == "1"
        target = 80 if limit_on else 100
        if c["full"]:
            if status in ("Charging", "Full", "Not charging") and cap >= target - 1 and not self.full_sent:
                self.full_sent = True
                notify(f"Battery charged to {cap}%",
                       "It stops here to protect the battery." if limit_on else "You can unplug the charger.",
                       "battery-full-charged-symbolic")
            elif cap < target - 5:
                self.full_sent = False
        if c["low"]:
            if status == "Discharging" and cap <= c["low_at"] and not self.low_sent:
                self.low_sent = True
                notify(f"Battery low: {cap}%", "Plug in the charger soon.", "battery-caution-symbolic")
            elif status != "Discharging" or cap > c["low_at"] + 5:
                self.low_sent = False


# ---------------------------------------------------------------- tray

class Tray:
    def __init__(self):
        self.updating = False
        self.refresh_mgr = RefreshManager()
        self.dnd = DndManager()
        self.alerts = Alerts()
        self.preset_names = None
        self.profile_cache, self.profile_when = None, 0
        self.mic_cache, self.mic_when = None, 0
        if Notify:
            Notify.init("Nitro Control")
        self.indicator = None
        if AppIndicator:
            self.indicator = AppIndicator.Indicator.new(
                "nitro-control", "power-profile-balanced-symbolic",
                AppIndicator.IndicatorCategory.HARDWARE)
            self.indicator.set_title("Nitro Control")
            self.indicator.set_status(AppIndicator.IndicatorStatus.ACTIVE)
            self.indicator.set_menu(self.build_menu(nc.load_config()))
        self.tick()
        GLib.timeout_add_seconds(2, self.tick)

    def build_menu(self, cfg):
        menu = Gtk.Menu()
        self.info = Gtk.MenuItem(label="…")
        self.info.set_sensitive(False)
        menu.append(self.info)
        menu.append(Gtk.SeparatorMenuItem())

        self.mode_items = {}
        group = None
        for key in nc.PROFILES:
            item = Gtk.RadioMenuItem.new_with_label_from_widget(group, nc.PROFILE_NAMES[key])
            group = group or item
            item.connect("toggled", self.on_mode, key)
            menu.append(item)
            self.mode_items[key] = item
        menu.append(Gtk.SeparatorMenuItem())

        presets = Gtk.MenuItem(label="Presets")
        sub = Gtk.Menu()
        self.preset_items = {}
        group = None
        for name in [None] + [p["name"] for p in cfg["presets"]]:
            item = Gtk.RadioMenuItem.new_with_label_from_widget(group, name or "No preset")
            group = group or item
            item.connect("toggled", self.on_preset, name)
            sub.append(item)
            self.preset_items[name] = item
        presets.set_submenu(sub)
        menu.append(presets)
        self.preset_names = [p["name"] for p in cfg["presets"]]

        fans = Gtk.MenuItem(label="Fans")
        sub = Gtk.Menu()
        self.fan_items = {}
        group = None
        for key in nc.FAN_MODES:
            item = Gtk.RadioMenuItem.new_with_label_from_widget(group, nc.FAN_MODE_NAMES[key])
            group = group or item
            item.connect("toggled", self.on_fan, key)
            sub.append(item)
            self.fan_items[key] = item
        sub.append(Gtk.SeparatorMenuItem())
        self.clean_item = Gtk.MenuItem(label="Clean fans (45 s at Max)")
        self.clean_item.connect("activate", lambda *_: run_helper("fan", "clean"))
        sub.append(self.clean_item)
        fans.set_submenu(sub)
        menu.append(fans)

        self.auto_item = Gtk.CheckMenuItem(label="Auto-switch modes")
        self.auto_item.connect("toggled", self.on_auto)
        menu.append(self.auto_item)
        menu.append(Gtk.SeparatorMenuItem())

        self.mic_item = Gtk.CheckMenuItem(label="Microphone muted")
        self.mic_item.connect("toggled", self.on_mic)
        menu.append(self.mic_item)
        self.cam_item = Gtk.CheckMenuItem(label="Webcam off")
        self.cam_item.connect("toggled", self.on_cam)
        menu.append(self.cam_item)
        menu.append(Gtk.SeparatorMenuItem())

        open_item = Gtk.MenuItem(label="Open Nitro Control")
        open_item.connect("activate", lambda *_: subprocess.Popen([APP]))
        menu.append(open_item)
        quit_item = Gtk.MenuItem(label="Quit Nitro Control")
        quit_item.connect("activate", self.on_quit)
        menu.append(quit_item)
        menu.show_all()
        return menu

    # ------------------------------------------------------------ actions

    def on_quit(self, *_):
        """Closes the window (if open) and this icon. The background service keeps
        running, so fans, modes and limits keep working; the icon comes back at the
        next login or when Nitro Control is opened."""
        app_id = os.environ.get("NITRO_APP_ID", "io.github.nitrocontrol")
        subprocess.run(["gdbus", "call", "--session", "--dest", app_id,
                        "--object-path", "/" + app_id.replace(".", "/"),
                        "--method", "org.gtk.Actions.Activate", "quit", "[]", "{}"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
        Gtk.main_quit()

    def on_mode(self, item, key):
        if not self.updating and item.get_active():
            run_helper("profile", key)

    def on_preset(self, item, name):
        if not self.updating and item.get_active():
            run_helper("preset", name or "off")

    def on_fan(self, item, key):
        if self.updating or not item.get_active():
            return
        if key == "curve":
            run_helper("fan", "curve")
        elif key == "custom":
            cfg = nc.load_config()
            run_helper("fan", "cpu", "custom", str(cfg["fan_custom"]["cpu"]))
            run_helper("fan", "gpu", "custom", str(cfg["fan_custom"]["gpu"]))
        else:
            run_helper("fan", "both", key)

    def on_auto(self, item):
        if self.updating:
            return
        a = nc.load_config()["auto_switch"]
        a["enabled"] = item.get_active()
        run_helper("settings", json.dumps({"auto_switch": a}))

    def on_mic(self, item):
        if not self.updating:
            set_mic_muted(item.get_active())
            self.mic_when = 0

    def on_cam(self, item):
        if not self.updating:
            run_helper("camera", "off" if item.get_active() else "on")

    # ------------------------------------------------------------ periodic

    def tick(self):
        cfg = nc.load_config()
        state = nc.load_state()
        ac = nc.on_ac()
        cpu, gpu, _ = nc.temps()
        # The mode comes from the service's state file: reading it from the
        # firmware every 2 seconds would briefly freeze the laptop each time.
        profile = state.get("profile") if state else None
        if not profile:
            if time.time() - self.profile_when > 15:
                self.profile_cache, self.profile_when = nc.get_profile(), time.time()
            profile = self.profile_cache

        if self.indicator:
            if [p["name"] for p in cfg["presets"]] != self.preset_names:
                self.indicator.set_menu(self.build_menu(cfg))
            self.updating = True
            choices = nc.profile_choices()
            for key, item in self.mode_items.items():
                item.set_visible(key in choices)
                item.set_active(key == profile)
            active = cfg["preset"]["active"]
            for name, item in self.preset_items.items():
                item.set_active(name == active)
            fan_ok = nc.fan_control_available()
            for key, item in self.fan_items.items():
                item.set_sensitive(fan_ok)
                p = nc.active_preset(cfg)
                item.set_active(key == (p["fans"] if p else cfg["fan_mode"]))
            self.clean_item.set_sensitive(fan_ok)
            self.auto_item.set_active(cfg["auto_switch"]["enabled"])
            if time.time() - self.mic_when > 10:
                self.mic_cache, self.mic_when = mic_muted(), time.time()
            m = self.mic_cache
            self.mic_item.set_visible(m is not None)
            self.mic_item.set_active(bool(m))
            cam = nc.camera_enabled()
            self.cam_item.set_visible(cam is not None)
            self.cam_item.set_active(cam is False)
            self.updating = False
            t = lambda v: "–" if v is None else f"{v // 1000}°C"  # noqa: E731
            extra = f" · {active}" if active else ""
            self.info.set_label(f"{nc.PROFILE_NAMES.get(profile, 'Unknown')}{extra} · CPU {t(cpu)} · GPU {t(gpu)}")
            self.indicator.set_icon_full(MODE_ICONS.get(profile, "power-profile-balanced-symbolic"),
                                         nc.PROFILE_NAMES.get(profile, ""))

        self.refresh_mgr.update(cfg, ac)
        self.dnd.update(cfg, state)
        self.alerts.update(cfg, state, cpu, gpu)
        return True


if __name__ == "__main__":
    import signal
    tray = Tray()
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, Gtk.main_quit)
    try:
        Gtk.main()
    finally:
        tray.dnd.restore()
        tray.refresh_mgr.restore()
