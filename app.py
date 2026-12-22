#!/usr/bin/python3
"""Nitro Control: a NitroSense-style app for Acer Nitro laptops on Linux.

Tabs: Modes, Fans, Battery, Monitor, Automation, System. Hardware changes go
through helper.py (allowed by polkit without a password); installing, repairing
and removing go through admin.py (asks for your password). Automation runs in
the background service (daemon.py) and the top-bar icon (tray.py)."""

import collections
import glob
import json
import os
import re
import signal
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import nitrocore as nc  # noqa: E402

import gi  # noqa: E402

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk  # noqa: E402

APP_ID = os.environ.get("NITRO_APP_ID", "io.github.nitrocontrol")
HIDDEN_QUIT_S = int(os.environ.get("NITRO_HIDDEN_QUIT_S", 120))   # hidden this long: close for real
ROOT = nc.ROOT
LIB = os.path.dirname(os.path.realpath(__file__))
HELPER = os.environ.get("NITRO_HELPER", "/usr/local/lib/nitro-control/helper.py")
ADMIN = os.environ.get("NITRO_ADMIN", "/usr/local/lib/nitro-control/admin.py")
REFRESH_SECONDS = 2
SAFETY_TEMP_C = 92     # custom fan speeds fall back to Auto above this (window open)
DEBOUNCE_MS = 600
COOLING_TEST_SECONDS = 120
MANGOHUD_ENV = os.path.expanduser("~/.config/environment.d/90-nitro-mangohud.conf")
MANGOHUD_CONF = os.path.expanduser("~/.config/MangoHud/MangoHud.conf")

MODES = [
    ("low-power", "Eco", "Lowest power use, longest battery life", "power-profile-power-saver-symbolic"),
    ("quiet", "Quiet", "Quiet fans, lower temperatures", "weather-clear-night-symbolic"),
    ("balanced", "Balanced", "Everyday use", "power-profile-balanced-symbolic"),
    ("balanced-performance", "Performance", "More power for games and heavy work",
     "power-profile-performance-symbolic"),
    ("performance", "Turbo", "Maximum power, fans run fast", "speedometer-symbolic"),
]
FANS = [("cpu", "CPU fan", 1), ("gpu", "GPU fan", 2)]
PWM_ENABLE_TO_MODE = {"2": "auto", "0": "max", "1": "custom"}
GPU_MODES = [("nvidia", "NVIDIA", "Best performance, uses the most battery"),
             ("on-demand", "Hybrid", "Intel graphics, NVIDIA only when an app needs it"),
             ("intel", "Intel only", "Longest battery life, NVIDIA card switched off")]
BATTERY_STATUS = {"Charging": "charging", "Discharging": "on battery", "Full": "full",
                  "Not charging": "plugged in, not charging"}
THEMES = [("system", "Follow system"), ("light", "Light"), ("dark", "Dark")]
ACCENT_NAMES = [("system", "System"), ("red", "Nitro red"), ("blue", "Blue"), ("green", "Green"),
                ("purple", "Purple"), ("orange", "Orange")]
CPU_COLOR = (0.90, 0.38, 0.0)
GPU_COLOR = (0.18, 0.76, 0.49)
LINE_COLOR = (0.21, 0.52, 0.89)
MANGOHUD_DEFAULT_CONF = """# Made by Nitro Control. Press Right Shift + F12 in a game to hide or show it.
fps
frametime=0
cpu_temp
gpu_temp
cpu_power
gpu_power
fan
position=top-left
toggle_hud=Shift_R+F12
"""

CSS = """
.mode-btn { padding: 10px 14px; border-radius: 12px; }
.mode-btn:checked { background: alpha(@accent_bg_color, 0.85); color: @accent_fg_color; }
.mode-title { font-weight: bold; font-size: 1.05em; }
.mode-desc { font-size: 0.9em; opacity: 0.8; }
.current-mode { font-size: 1.6em; font-weight: 800; }
.fanmode-btn { padding: 8px 0; font-weight: bold; }
.graph-card { border-radius: 12px; padding: 8px; }
.legend-cpu { color: rgb(230, 97, 0); font-weight: bold; }
.legend-gpu { color: rgb(46, 194, 126); font-weight: bold; }
.test-result { font-weight: bold; }
"""


# ---------------------------------------------------------------- readings

def read_fan_mode():
    acer = nc.find_hwmon("acer")
    return PWM_ENABLE_TO_MODE.get(nc.read(acer + "/pwm1_enable") or "") if acer else None


def read_fan_pct(channel):
    acer = nc.find_hwmon("acer")
    v = nc.read_int(f"{acer}/pwm{channel}") if acer else None
    return None if v is None else round(v * 100 / 255)


class CpuUsage:
    def __init__(self):
        self.prev = None

    def sample(self):
        line = (nc.read(ROOT + "/proc/stat") or "").split("\n")[0].split()
        if len(line) < 5 or line[0] != "cpu":
            return None
        vals = [int(x) for x in line[1:]]
        idle, total = vals[3] + vals[4], sum(vals)
        result = None
        if self.prev and total > self.prev[0]:
            dt, di = total - self.prev[0], idle - self.prev[1]
            result = 100 * (dt - di) / dt
        self.prev = (total, idle)
        return result


def cpu_freq_ghz():
    vals = [nc.read_int(f) for f in glob.glob(ROOT + "/sys/devices/system/cpu/cpu[0-9]*/cpufreq/scaling_cur_freq")]
    vals = [v for v in vals if v]
    return sum(vals) / len(vals) / 1e6 if vals else None


def memory():
    info = {}
    for line in (nc.read(ROOT + "/proc/meminfo") or "").splitlines():
        k, _, v = line.partition(":")
        if v.split():
            info[k] = int(v.split()[0])
    total, avail = info.get("MemTotal"), info.get("MemAvailable")
    return None if not total or avail is None else ((total - avail) / 1048576, total / 1048576)


def battery_settings():
    d = ROOT + "/sys/bus/wmi/drivers/acer-wmi-battery"
    if not os.path.exists(d + "/health_mode"):
        return None
    return {"limit": nc.read_int(d + "/health_mode"), "calibrate": nc.read_int(d + "/calibration_mode"),
            "temp": nc.read_int(d + "/temperature")}


def nvidia_gpu_awake():
    for d in glob.glob(ROOT + "/sys/bus/pci/devices/*"):
        if nc.read(d + "/vendor") == "0x10de" and (nc.read(d + "/class") or "").startswith("0x03"):
            return nc.read(d + "/power/runtime_status") != "suspended"
    return None


def ssd_list():
    """[(name, model, temp millideg)] for NVMe drives."""
    out = []
    for h in nc.find_hwmons("nvme"):
        dev = os.path.basename(os.path.realpath(h + "/device"))
        model = nc.read(ROOT + f"/sys/class/nvme/{dev}/model") or dev
        out.append((dev, model.strip(), nc.read_int(h + "/temp1_input")))
    return out


def fmt_temp(m):
    return "–" if m is None else f"{m / 1000:.0f} °C"


def fmt_hours(h):
    if h is None:
        return "–"
    hh, mm = int(h), int(round((h - int(h)) * 60))
    if mm == 60:
        hh, mm = hh + 1, 0
    return f"{hh} h {mm:02d} min" if hh else f"{mm} min"


def mode_name(key):
    return nc.PROFILE_NAMES.get(key, key or "Unknown")


def preset_summary(p):
    bits = [mode_name(nc.fallback_mode(p["mode"]) or p["mode"]), f"{nc.FAN_MODE_NAMES[p['fans']]} fans"]
    if p["refresh"] != "none":
        bits.append("highest refresh rate" if p["refresh"] == "max" else "60 Hz")
    if p["pl"]:
        bits.append(f"{p['pl'][0]} W / {p['pl'][1]} W")
    return " · ".join(bits)


def program_running(pattern):
    return subprocess.run(["pgrep", "-u", str(os.getuid()), "-f", pattern],
                          capture_output=True).returncode == 0


# ---------------------------------------------------------------- UI helpers

def value_row(group, title, subtitle=None):
    row = Adw.ActionRow(title=title)
    if subtitle:
        row.set_subtitle(subtitle)
    label = Gtk.Label(label="–", css_classes=["numeric"], xalign=1)
    row.add_suffix(label)
    group.add(row)
    return label


def page_box():
    scroller = Gtk.ScrolledWindow(vexpand=True)
    clamp = Adw.Clamp(maximum_size=640)
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18,
                  margin_top=18, margin_bottom=18, margin_start=14, margin_end=14)
    clamp.set_child(box)
    scroller.set_child(clamp)
    return scroller, box


def note(text):
    return Gtk.Label(label=text, wrap=True, xalign=0, css_classes=["dim-label", "caption"])


def button(label, cb, css=None, icon=None):
    b = Gtk.Button(valign=Gtk.Align.CENTER)
    if icon:
        b.set_icon_name(icon)
        b.set_tooltip_text(label)
        b.add_css_class("flat")
    else:
        b.set_label(label)
    if css:
        b.add_css_class(css)
    b.connect("clicked", lambda *_: cb())
    return b


class Combo:
    """An Adw.ComboRow over a list of (key, label)."""

    def __init__(self, title, items, on_change, subtitle=None):
        self.keys = [k for k, _ in items]
        self.row = Adw.ComboRow(title=title, model=Gtk.StringList.new([l for _, l in items]))
        if subtitle:
            self.row.set_subtitle(subtitle)
        self.row.connect("notify::selected", lambda *_: on_change())

    def get(self):
        return self.keys[self.row.get_selected()]

    def set(self, key):
        if key in self.keys:
            self.row.set_selected(self.keys.index(key))


def mode_items():
    choices = nc.profile_choices() or [m[0] for m in MODES]
    return [(k, n) for k, n, _, _ in MODES if k in choices]


def draw_grid(cr, fg, x0, y0, w, h, ys, ylab, xs, xlab, height):
    cr.set_font_size(10)
    for v in ys:
        y = ylab(v)
        cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.13)
        cr.move_to(x0, y)
        cr.line_to(x0 + w, y)
        cr.set_line_width(1)
        cr.stroke()
    cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.6)
    for v, text in ys.items():
        cr.move_to(2, ylab(v) + 4)
        cr.show_text(text)
    for x, text in xs:
        cr.move_to(min(max(0, xlab(x) - 14), x0 + w - 30), height - 4)
        cr.show_text(text)


class CurveEditor:
    """Four temperature → speed points with a live graph."""

    def __init__(self, group, title, on_change, temp_fn):
        self.on_change = on_change
        self.temp_fn = temp_fn
        self.updating = False
        self.area = Gtk.DrawingArea(content_height=160, hexpand=True)
        self.area.set_draw_func(self.draw)
        group.add(Gtk.Frame(child=self.area, css_classes=["graph-card"], margin_bottom=6))
        self.spins = []
        for i in range(4):
            row = Adw.ActionRow(title=f"{title}: point {i + 1}")
            t = Gtk.SpinButton.new_with_range(30, 94, 1)
            p = Gtk.SpinButton.new_with_range(nc.FAN_MIN_PCT, 100, 5)
            for spin, unit in ((t, "°C"), (p, "%")):
                spin.set_valign(Gtk.Align.CENTER)
                spin.connect("value-changed", self.changed)
                row.add_suffix(spin)
                row.add_suffix(Gtk.Label(label=unit, css_classes=["dim-label"]))
            group.add(row)
            self.spins.append((t, p, row))

    def load(self, curve):
        pts = (curve + [curve[-1]] * 4)[:4]
        self.updating = True
        for (t, p, row), (temp, pct) in zip(self.spins, pts):
            t.set_value(temp)
            p.set_value(pct)
            row.set_subtitle("")
        self.updating = False
        self.area.queue_draw()

    def get(self):
        return [[int(t.get_value()), int(p.get_value())] for t, p, _ in self.spins]

    def changed(self, *_):
        if self.updating:
            return
        self.area.queue_draw()
        try:
            nc.validate_section("fan_curve", self.get())
            self.spins[0][2].set_subtitle("")
        except ValueError as e:
            self.spins[0][2].set_subtitle(f"Not saved: {e}")
            return
        self.on_change()

    def draw(self, area, cr, w, h):
        fg = area.get_color()
        x0, y0, gw, gh = 34, 8, w - 42, h - 28
        x = lambda t: x0 + (t - 30) / 70 * gw            # noqa: E731
        y = lambda p: y0 + gh - p / 100 * gh               # noqa: E731
        draw_grid(cr, fg, x0, y0, gw, gh, {0: "0%", 50: "50%", 100: "100%"}, y,
                  [(t, f"{t}°") for t in (30, 50, 70, 90)], x, h)
        pts = self.get()
        cr.set_source_rgb(*LINE_COLOR)
        cr.set_line_width(2.5)
        cr.move_to(x(30), y(pts[0][1]))
        for t, p in pts:
            cr.line_to(x(t), y(p))
        cr.line_to(x(nc.FAN_EMERGENCY_C), y(pts[-1][1]))
        cr.line_to(x(nc.FAN_EMERGENCY_C), y(100))
        cr.line_to(x(100), y(100))
        cr.stroke()
        for t, p in pts:
            cr.arc(x(t), y(p), 4, 0, 6.3)
            cr.fill()
        t = self.temp_fn()
        if t is not None:
            t = min(100, max(30, t / 1000))
            cr.set_source_rgb(*CPU_COLOR)
            cr.set_line_width(1.5)
            cr.move_to(x(t), y0)
            cr.line_to(x(t), y0 + gh)
            cr.stroke()


class CoolingTest:
    """Loads every CPU core for two minutes and records how the cooling copes."""

    def __init__(self):
        self.procs = []
        self.source = None
        self.samples = []

    @property
    def running(self):
        return bool(self.procs)

    def start(self, on_tick, on_done):
        self.on_tick, self.on_done = on_tick, on_done
        self.samples = []
        self.start_time = time.time()
        self.throttle_start = nc.read_int(nc.THROTTLE_COUNT)
        self.freq_idle = cpu_freq_ghz()
        n = os.cpu_count() or 4
        self.procs = [subprocess.Popen([sys.executable, "-c", "while True: pass"],
                                       start_new_session=True) for _ in range(n)]
        self.source = GLib.timeout_add_seconds(1, self.tick)

    def tick(self):
        cpu, gpu, _ = nc.temps()
        self.samples.append({"t": time.time() - self.start_time, "cpu": cpu, "gpu": gpu,
                             "rpm": nc.fan_rpms(), "freq": cpu_freq_ghz()})
        left = COOLING_TEST_SECONDS - (time.time() - self.start_time)
        if left <= 0:
            self.stop()
            self.on_done(self.result())
            return False
        self.on_tick(1 - left / COOLING_TEST_SECONDS, self.samples[-1], left)
        return True

    def stop(self):
        for p in self.procs:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except OSError:
                pass
        for p in self.procs:
            try:
                p.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
        self.procs = []
        if self.source:
            GLib.source_remove(self.source)
            self.source = None

    def result(self):
        s = self.samples
        cpu_peak = max((x["cpu"] for x in s if x["cpu"]), default=None)
        rpm_peak = max((max(r for r in x["rpm"] if r) for x in s if any(x["rpm"])), default=None)
        early = [x["freq"] for x in s if x["freq"] and 2 <= x["t"] <= 12]
        late = [x["freq"] for x in s if x["freq"] and x["t"] >= COOLING_TEST_SECONDS - 30]
        f_early = sum(early) / len(early) if early else None
        f_late = sum(late) / len(late) if late else None
        tc = nc.read_int(nc.THROTTLE_COUNT)
        throttles = tc - self.throttle_start if tc is not None and self.throttle_start is not None else None
        drop = round((1 - f_late / f_early) * 100) if f_early and f_late else None
        hot = (cpu_peak or 0) >= 95000
        if hot or (throttles and drop is not None and drop > 10):
            verdict = ("Your cooling is struggling: the CPU got so hot it had to slow down. Try Max fans, "
                       "a laptop stand, or cleaning the vents.")
        elif throttles:
            verdict = ("Your cooling is keeping up, but only just: the CPU kept its full speed while touching its "
                       "heat limit now and then. Max fans or a laptop stand give it more room.")
        elif drop and drop > 20:
            verdict = ("Cooling is OK, but the CPU speed dropped a fair bit as it warmed up. That's normal in "
                       "quieter modes; in Performance it can mean the cooling is near its limit.")
        else:
            verdict = "Your cooling is keeping up well."
        return {"cpu_peak": cpu_peak, "rpm_peak": rpm_peak, "f_early": f_early, "f_late": f_late,
                "drop": drop, "throttles": throttles, "verdict": verdict}


# ---------------------------------------------------------------- window

class NitroWindow(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="Nitro Control")
        self.set_default_size(880, 800)
        self.updating = False
        self.cpu = CpuUsage()
        self.gpu_stats = None
        self.gpu_query_running = False
        self.gpu_apps = None
        self.last_gpu_apps = 0
        self.pending_fan = {}
        self.pending = {}
        self.cfg = nc.load_config()
        self.cfg_mtime = None
        self.state = None
        self.local_history = collections.deque(maxlen=300)
        self.bat_calib_running = False
        self.gpu_mode = None
        self.shown_errors = set()
        self.cooling = CoolingTest()
        self.preset_rows = []
        self.rule_rows = []
        self.ui = nc.load_ui()
        self.in_tray = False
        # Mode, fan mode and battery temperature are firmware reads that briefly
        # freeze the whole laptop (a dropped frame in games), so they come from
        # the service's state file or a short cache instead of every refresh.
        self.cache = {}
        self.expect_profile = None
        self.connect("close-request", self.on_close)

        self.toasts = Adw.ToastOverlay()
        view = Adw.ToolbarView()
        header = Adw.HeaderBar()
        self.stack = Adw.ViewStack()
        header.set_title_widget(Adw.ViewSwitcher(stack=self.stack, policy=Adw.ViewSwitcherPolicy.WIDE))
        view.add_top_bar(header)
        self.banner = Adw.Banner(button_label="Turn off")
        self.banner.connect("button-clicked", lambda *_: self.run_helper(["preset", "off"], "turn the preset off"))
        view.add_top_bar(self.banner)
        view.set_content(self.stack)
        self.toasts.set_child(view)
        self.set_content(self.toasts)

        self.modes_stack = Gtk.Stack()
        self.modes_stack.add_named(Adw.StatusPage(
            icon_name="dialog-warning-symbolic", title="Performance modes are not enabled",
            description="Use Repair in the System tab, or run: sudo ./install.sh"), "missing")
        self.modes_page = None
        self.mode_buttons = {}
        self.stack.add_titled_with_icon(self.modes_stack, "modes", "Modes", "power-profile-performance-symbolic")

        self.fans_stack = Gtk.Stack()
        self.fans_stack.add_named(Adw.StatusPage(
            icon_name="weather-windy-symbolic", title="Fan control is not turned on",
            description="Your fan speeds can be read, but not changed yet. Turn it on in the System tab "
                        "(Maintenance → Fan control); it tests the fans safely first."), "missing")
        self.fans_stack.add_named(self.build_fans_page(), "fans")
        self.stack.add_titled_with_icon(self.fans_stack, "fans", "Fans", "weather-windy-symbolic")
        self.stack.add_titled_with_icon(self.build_battery_page(), "battery", "Battery", "battery-symbolic")
        self.stack.add_titled_with_icon(self.build_monitor_page(), "monitor", "Monitor",
                                        "utilities-system-monitor-symbolic")
        self.stack.add_titled_with_icon(self.build_automation_page(), "automation", "Automation",
                                        "preferences-system-time-symbolic")
        self.stack.add_titled_with_icon(self.build_system_page(), "system", "System",
                                        "preferences-system-symbolic")

        self.load_settings_widgets()
        self.query_gpu_mode()
        self.refresh()
        GLib.timeout_add_seconds(REFRESH_SECONDS, self.refresh)

    def cached(self, key, seconds, fn):
        hit = self.cache.get(key)
        if hit is None or time.time() - hit[0] > seconds:
            hit = (time.time(), fn())
            self.cache[key] = hit
        return hit[1]

    def current_profile(self):
        st = self.state
        if self.expect_profile:
            key, since = self.expect_profile
            if st and (st.get("profile") == key or since + 3 < st.get("time", 0) < time.time() + 5):
                self.expect_profile = None          # the service has caught up
            elif time.time() - since < 6:
                return key
            else:
                self.expect_profile = None
        if st and st.get("profile"):
            return st["profile"]
        return self.cached("profile", 10, nc.get_profile)

    def quit_if_hidden(self, gen):
        if self.in_tray and gen == self.hide_gen and not self.cooling.running:
            self.get_application().quit()
        return False

    def on_close(self, *_):
        if self.cooling.running:
            self.cooling.stop()
        if self.ui["close_to_tray"] and not ROOT and program_running("nitro-control/tray.py"):
            self.set_visible(False)          # stays in the top bar
            self.in_tray = True
            # A hidden window still holds ~300 MB of memory. Reopening takes
            # under 2 seconds, so after a while hidden the window closes for
            # real; the top-bar icon and the service keep running.
            self.hide_gen = getattr(self, "hide_gen", 0) + 1
            gen = self.hide_gen
            GLib.timeout_add_seconds(HIDDEN_QUIT_S, lambda: self.quit_if_hidden(gen))
            return True
        return False

    # ============================================================ Modes

    def build_modes_page(self, choices):
        scroller, box = page_box()
        box.append(Gtk.Label(label="CURRENT MODE", css_classes=["dim-label", "caption-heading"]))
        self.current_label = Gtk.Label(label="…", css_classes=["current-mode"])
        box.append(self.current_label)
        self.auto_reason_label = Gtk.Label(css_classes=["dim-label"])
        box.append(self.auto_reason_label)

        modes_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        leader = None
        self.mode_buttons = {}
        for key, title, desc, icon in MODES:
            if key not in choices:
                continue
            btn = Gtk.ToggleButton(css_classes=["mode-btn"])
            row = Gtk.Box(spacing=14)
            row.append(Gtk.Image(icon_name=icon, pixel_size=28))
            text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            text.append(Gtk.Label(label=title, xalign=0, css_classes=["mode-title"]))
            text.append(Gtk.Label(label=desc, xalign=0, wrap=True, css_classes=["mode-desc"]))
            row.append(text)
            btn.set_child(row)
            if leader is None:
                leader = btn
            else:
                btn.set_group(leader)
            btn.connect("toggled", self.on_mode_toggled, key)
            modes_box.append(btn)
            self.mode_buttons[key] = btn
        box.append(modes_box)

        self.presets_group = Adw.PreferencesGroup(
            title="Presets", description="One click for a mode, a fan setting, power limits and a screen "
                                         "refresh rate together. Turning a preset off puts back what you had.")
        self.presets_group.set_header_suffix(button("Add preset", lambda: self.edit_preset(None),
                                                    icon="list-add-symbolic"))
        box.append(self.presets_group)
        self.preset_rows = []

        quick = Adw.PreferencesGroup(title="Quick settings")
        self.quick_auto_row = Adw.SwitchRow(title="Auto-switch modes")
        self.quick_auto_row.connect("notify::active", self.on_quick_auto_toggled)
        quick.add(self.quick_auto_row)
        box.append(quick)

        glance = Adw.PreferencesGroup(title="At a glance")
        self.glance_cpu = value_row(glance, "CPU temperature")
        self.glance_gpu = value_row(glance, "GPU temperature")
        self.glance_fans = value_row(glance, "Fans")
        self.glance_power = value_row(glance, "Power")
        box.append(glance)
        box.append(note("Tip: the NitroSense key on your keyboard also cycles modes; this window follows along."))
        return scroller

    def rebuild_presets(self):
        for r in self.preset_rows:
            self.presets_group.remove(r)
        self.preset_rows = []
        active = self.cfg["preset"]["active"]
        for p in self.cfg["presets"]:
            row = Adw.ActionRow(title=p["name"], subtitle=preset_summary(p))
            on = active and p["name"].lower() == active.lower()
            if on:
                row.add_prefix(Gtk.Image(icon_name="object-select-symbolic"))
                row.add_suffix(button("Turn off", lambda: self.run_helper(["preset", "off"], "turn the preset off"),
                                      css="destructive-action"))
            else:
                row.add_suffix(button("Use", lambda n=p["name"]: self.run_helper(["preset", n], f"turn on {n}"),
                                      css="suggested-action"))
            row.add_suffix(button("Edit", lambda p=p: self.edit_preset(p), icon="document-edit-symbolic"))
            self.presets_group.add(row)
            self.preset_rows.append(row)
        self.presets_key = json.dumps([self.cfg["presets"], active])

    def edit_preset(self, preset):
        new = preset is None
        p = preset or {"name": "", "mode": "balanced", "fans": "auto", "refresh": "none", "pl": None}
        group = Adw.PreferencesGroup()
        name = Adw.EntryRow(title="Name", text=p["name"])
        group.add(name)
        mode = Combo("Mode", mode_items(), lambda: None)
        mode.set(nc.fallback_mode(p["mode"]) or p["mode"])
        group.add(mode.row)
        fans = Combo("Fans", [(k, nc.FAN_MODE_NAMES[k]) for k in nc.FAN_MODES], lambda: None)
        fans.set(p["fans"])
        group.add(fans.row)
        refresh = Combo("Screen refresh rate", [(k, nc.REFRESH_NAMES[k]) for k in nc.REFRESH_CHOICES], lambda: None)
        refresh.set(p["refresh"])
        group.add(refresh.row)
        pl_on = Adw.SwitchRow(title="Custom CPU power limits", active=bool(p["pl"]))
        group.add(pl_on)
        pl1 = Adw.SpinRow.new_with_range(10, 80, 1)
        pl1.set_title("Sustained power (W)")
        pl1.set_value((p["pl"] or [35, 70])[0])
        pl2 = Adw.SpinRow.new_with_range(15, 140, 1)
        pl2.set_title("Boost power (W)")
        pl2.set_value((p["pl"] or [35, 70])[1])
        group.add(pl1)
        group.add(pl2)
        sync = lambda *_: (pl1.set_sensitive(pl_on.get_active()), pl2.set_sensitive(pl_on.get_active()))  # noqa
        pl_on.connect("notify::active", sync)
        sync()

        dialog = Adw.AlertDialog(heading="New preset" if new else f"Edit {p['name']}")
        dialog.set_extra_child(group)
        dialog.add_response("cancel", "Cancel")
        if not new:
            dialog.add_response("delete", "Delete")
            dialog.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.add_response("save", "Save")
        dialog.set_response_appearance("save", Adw.ResponseAppearance.SUGGESTED)

        def done(_d, r):
            presets = [dict(x) for x in self.cfg["presets"]]
            idx = None if new else next(i for i, x in enumerate(presets) if x["name"] == p["name"])
            if r == "delete":
                presets.pop(idx)
            elif r == "save":
                a, b = int(pl1.get_value()), int(pl2.get_value())
                entry = {"name": name.get_text().strip(), "mode": mode.get(), "fans": fans.get(),
                         "refresh": refresh.get(), "pl": [a, max(a, b)] if pl_on.get_active() else None}
                if new:
                    presets.append(entry)
                else:
                    presets[idx] = entry
            else:
                return
            try:
                nc.validate_section("presets", presets)
            except ValueError as e:
                self.toasts.add_toast(Adw.Toast(title=f"Not saved: {e}", timeout=5))
                return
            self.run_helper(["settings", json.dumps({"presets": presets})], "save the preset")
        dialog.connect("response", done)
        dialog.present(self)

    def refresh_modes(self):
        if not nc.find_profile_dir():
            self.modes_stack.set_visible_child_name("missing")
            return
        choices = nc.profile_choices()
        wanted = {m[0] for m in MODES if m[0] in choices}
        if self.modes_page is None or set(self.mode_buttons) != wanted:
            if self.modes_page is not None:
                self.modes_stack.remove(self.modes_page)
            self.modes_page = self.build_modes_page(choices)
            self.modes_stack.add_named(self.modes_page, "modes")
            self.presets_key = None
        self.modes_stack.set_visible_child_name("modes")
        if self.presets_key != json.dumps([self.cfg["presets"], self.cfg["preset"]["active"]]):
            self.rebuild_presets()

        current = self.current_profile()
        a = self.cfg["auto_switch"]
        self.updating = True
        for key, btn in self.mode_buttons.items():
            btn.set_active(key == current)
        self.quick_auto_row.set_active(a["enabled"])
        self.updating = False
        self.current_label.set_label(mode_name(current))
        reason = self.state.get("auto_reason") if self.state else None
        self.auto_reason_label.set_visible(bool(reason))
        self.auto_reason_label.set_label(f"Chosen automatically: {reason}" if reason else "")

        p = nc.active_preset(self.cfg)
        self.banner.set_title(f"{p['name']} preset is on: {preset_summary(p)}" if p else "")
        self.banner.set_revealed(bool(p))

        app = self.state.get("app") if self.state else None
        if not a["enabled"]:
            sub = "Off. Choose what it does in the Automation tab"
        elif p:
            sub = "Paused while a preset is on"
        elif not self.state:
            sub = "The background service isn't running, so auto-switch is paused"
        elif app:
            sub = f"{app[0]} is running: {mode_name(app[1])}"
        else:
            sub = f"Plugged in: {mode_name(a['ac_mode'])} · On battery: {mode_name(a['battery_mode'])}"
        self.quick_auto_row.set_subtitle(sub)

    def on_mode_toggled(self, btn, key):
        if not self.updating and btn.get_active():
            self.expect_profile = (key, time.time())
            self.run_helper(["profile", key], f"switch to {mode_name(key)}")

    def on_quick_auto_toggled(self, row, _p):
        if not self.updating:
            self.auto_enabled.set_active(row.get_active())    # saves through the Automation page

    # ============================================================ Fans

    def build_fans_page(self):
        scroller, box = page_box()
        mode_group = Adw.PreferencesGroup(
            title="Fan mode",
            description="Auto lets the laptop decide. Max runs both fans at full speed. Custom uses fixed "
                        "speeds. Curve sets the speed from the temperature, using your curve below.")
        linked = Gtk.Box(css_classes=["linked"], homogeneous=True, margin_top=6)
        self.fan_mode_buttons = {}
        leader = None
        for key in nc.FAN_MODES:
            b = Gtk.ToggleButton(label=nc.FAN_MODE_NAMES[key], css_classes=["fanmode-btn"], hexpand=True)
            if leader is None:
                leader = b
            else:
                b.set_group(leader)
            b.connect("toggled", self.on_fan_mode_toggled, key)
            linked.append(b)
            self.fan_mode_buttons[key] = b
        mode_group.add(linked)
        box.append(mode_group)

        self.custom_group = Adw.PreferencesGroup(
            title="Custom speed",
            description=f"Between {nc.FAN_MIN_PCT}% and 100%. If the CPU or GPU passes {SAFETY_TEMP_C} °C "
                        "while this window is open, fans switch back to Auto.")
        self.fan_scales = {}
        for key, title, _ in FANS:
            row = Adw.ActionRow(title=title)
            scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, nc.FAN_MIN_PCT, 100, 5)
            scale.set_hexpand(True)
            scale.set_size_request(260, -1)
            scale.set_draw_value(True)
            scale.set_format_value_func(lambda _s, v: f"{v:.0f}%")
            scale.connect("value-changed", self.on_fan_scale_changed, key)
            row.add_suffix(scale)
            self.custom_group.add(row)
            self.fan_scales[key] = scale
        box.append(self.custom_group)

        self.curve_group = Adw.PreferencesGroup(
            title="Fan curve",
            description=f"Between points the speed changes smoothly. At {nc.FAN_EMERGENCY_C} °C the fans always "
                        "go to Max. This keeps working after you close the window.")
        self.split_row = Adw.SwitchRow(title="Separate curves for the CPU and GPU fans",
                                       subtitle="Off: both fans follow the hotter of CPU and GPU")
        self.split_row.connect("notify::active",
                               lambda *_: self.save_later("fan_curve_split", self.split_row.get_active, 100))
        self.curve_group.add(self.split_row)
        self.curve_cpu = CurveEditor(self.curve_group, "CPU fan",
                                     lambda: self.save_later("fan_curve", self.curve_cpu.get), self.curve_temp_cpu)
        self.curve_status = value_row(self.curve_group, "Fans now")
        box.append(self.curve_group)
        self.curve_gpu_group = Adw.PreferencesGroup(title="GPU fan curve")
        self.curve_gpu = CurveEditor(self.curve_gpu_group, "GPU fan",
                                     lambda: self.save_later("fan_curve_gpu", self.curve_gpu.get),
                                     lambda: nc.temps()[1])
        box.append(self.curve_gpu_group)

        clean = Adw.PreferencesGroup(title="Fan cleaning",
                                     description=f"Runs both fans at Max for {nc.FAN_CLEAN_SECONDS} seconds to blow "
                                                 "dust out of the vents. Do it every few weeks, ideally with the "
                                                 "laptop on a desk.")
        self.clean_row = Adw.ActionRow(title="Clean the fans")
        self.clean_btn = button("Start", lambda: self.run_helper(["fan", "clean"], "start fan cleaning"),
                                css="suggested-action")
        self.clean_row.add_suffix(self.clean_btn)
        clean.add(self.clean_row)
        box.append(clean)

        now = Adw.PreferencesGroup(title="Right now")
        self.fan_rpm_labels = {key: value_row(now, title) for key, title, _ in FANS}
        box.append(now)
        box.append(note("Your fan setting stays in effect after you close this window. Choosing a "
                        "performance mode can also change the fans."))
        return scroller

    def curve_temp_cpu(self):
        cpu, gpu, _ = nc.temps()
        if self.cfg["fan_curve_split"]:
            return cpu
        known = [v for v in (cpu, gpu) if v is not None]
        return max(known) if known else None

    def refresh_fans(self, cpu_t, gpu_t):
        rpms = nc.fan_rpms()
        for (key, _, _), rpm in zip(FANS, rpms):
            self.fan_rpm_labels[key].set_label("–" if rpm is None else f"{rpm} RPM")
        if not nc.fan_control_available():
            self.fans_stack.set_visible_child_name("missing")
            return
        self.fans_stack.set_visible_child_name("fans")

        preset = nc.active_preset(self.cfg)
        wanted = preset["fans"] if preset else self.cfg["fan_mode"]
        mode = "curve" if wanted == "curve" else self.cached("fan_mode", 15, read_fan_mode)
        cleaning = bool(self.state and self.state.get("fan_cleaning"))
        self.updating = True
        for key, b in self.fan_mode_buttons.items():
            b.set_active(key == mode and not cleaning)
        if mode == "custom":
            for key, _, ch in FANS:
                pct = self.cached(f"fan_pct{ch}", 15, lambda ch=ch: read_fan_pct(ch))
                if pct is not None and key not in self.pending_fan:
                    self.fan_scales[key].set_value(max(nc.FAN_MIN_PCT, pct))
        self.updating = False
        split = self.cfg["fan_curve_split"]
        self.custom_group.set_visible(mode != "curve")
        self.custom_group.set_sensitive(mode == "custom")
        self.curve_group.set_visible(mode == "curve")
        self.curve_gpu_group.set_visible(mode == "curve" and split)
        self.curve_cpu.area.queue_draw()
        self.curve_gpu.area.queue_draw()
        if mode == "curve":
            st = self.state or {}
            a, b = st.get("fan_curve_pct"), st.get("fan_curve_pct_gpu")
            pcts = "–" if a is None else (f"CPU {a}% · GPU {b}%" if split else f"{a}%")
            self.curve_status.set_label("background service not running" if not self.state else
                                        pcts + " · " + " · ".join(f"{r} RPM" for r in rpms if r is not None))

        until = nc.read_int(nc.CLEAN_UNTIL) or 0
        left = int(until - time.time())
        self.clean_btn.set_sensitive(not cleaning)
        self.clean_row.set_subtitle(f"Cleaning… {max(0, left)} s left" if cleaning else
                                    "Fans go back to your setting afterwards")

        hot = [t for t in (cpu_t, gpu_t) if t is not None and t >= SAFETY_TEMP_C * 1000]
        if mode == "custom" and hot and not preset:
            self.run_helper(["fan", "both", "auto"], "switch fans to Auto")
            self.toasts.add_toast(Adw.Toast(
                title=f"Running hot ({max(hot) // 1000} °C): fans switched back to Auto", timeout=6))

    def on_fan_mode_toggled(self, btn, key):
        if self.updating or not btn.get_active():
            return
        if key == "custom":
            self.run_helper(["fan", "cpu", "custom", str(int(self.fan_scales["cpu"].get_value()))], "set the CPU fan")
            self.run_helper(["fan", "gpu", "custom", str(int(self.fan_scales["gpu"].get_value()))], "set the GPU fan")
        elif key == "curve":
            self.run_helper(["fan", "curve"], "switch fans to the curve")
        else:
            self.run_helper(["fan", "both", key], f"set fans to {key.capitalize()}")

    def on_fan_scale_changed(self, scale, key):
        if self.updating:
            return
        if key in self.pending_fan:
            GLib.source_remove(self.pending_fan[key])
        self.pending_fan[key] = GLib.timeout_add(400, self.apply_fan_scale, key)

    def apply_fan_scale(self, key):
        self.pending_fan.pop(key, None)
        self.run_helper(["fan", key, "custom", str(int(self.fan_scales[key].get_value()))],
                        f"set the {key.upper()} fan")
        return False

    # ============================================================ Battery

    def build_battery_page(self):
        scroller, box = page_box()
        self.bat_missing = Adw.PreferencesGroup(
            title="Battery settings are not turned on",
            description="To use the 80% charge limit and battery calibration, use System → Maintenance → "
                        "Battery settings driver.")
        box.append(self.bat_missing)

        self.bat_charging_group = Adw.PreferencesGroup(title="Charging")
        self.bat_limit = Adw.SwitchRow(title="Limit charge to 80%",
                                       subtitle="Keeps the battery healthy for longer if you're usually plugged in")
        self.bat_limit.connect("notify::active", self.on_limit_changed)
        self.bat_charging_group.add(self.bat_limit)
        box.append(self.bat_charging_group)

        status = Adw.PreferencesGroup(title="Battery status")
        self.bat_charge = value_row(status, "Charge")
        self.bat_rate = value_row(status, "Charging / using")
        self.bat_left = value_row(status, "Time left at this rate")
        self.bat_health = value_row(status, "Health", "Capacity left compared to new")
        self.bat_cycles = value_row(status, "Charge cycles")
        self.bat_temp = value_row(status, "Battery temperature")
        box.append(status)

        times = Adw.PreferencesGroup(title="Battery time per mode",
                                     description="Learned from how much power each mode really uses on battery. "
                                                 "Use a mode on battery for a while and its estimate appears.")
        self.bat_time_rows = {}
        for key, name, _, _ in MODES:
            self.bat_time_rows[key] = (value_row(times, name), None)
        box.append(times)

        hist = Adw.PreferencesGroup(title="Battery health history",
                                    description="One reading per day. Batteries slowly lose capacity; a few % "
                                                "per year is normal.")
        self.health_area = Gtk.DrawingArea(content_height=150, hexpand=True)
        self.health_area.set_draw_func(self.draw_health)
        hist.add(Gtk.Frame(child=self.health_area, css_classes=["graph-card"]))
        box.append(hist)

        alerts = Adw.PreferencesGroup(title="Charge alerts", description="Notifications from the top-bar icon.")
        self.ca_enabled = Adw.SwitchRow(title="Charge alerts")
        self.ca_full = Adw.SwitchRow(title="When charging reaches the limit (80% or 100%)")
        self.ca_low = Adw.SwitchRow(title="When the battery runs low")
        self.ca_low_at = Adw.SpinRow.new_with_range(5, 50, 1)
        self.ca_low_at.set_title("Low means (%)")
        for r in (self.ca_enabled, self.ca_full, self.ca_low):
            r.connect("notify::active", lambda *_: self.save_later("charge_alerts", self.ca_value))
            alerts.add(r)
        self.ca_low_at.connect("notify::value", lambda *_: self.save_later("charge_alerts", self.ca_value))
        alerts.add(self.ca_low_at)
        box.append(alerts)

        lb = Adw.PreferencesGroup(title="Low battery action",
                                  description="On battery only. Eco mode stretches the last few percent; sleep "
                                              "saves your work before the laptop runs flat.")
        self.lb_enabled = Adw.SwitchRow(title="Low battery action")
        self.lb_eco = Adw.SpinRow.new_with_range(5, 50, 1)
        self.lb_eco.set_title("Switch to Eco at (%)")
        self.lb_sleep = Adw.SpinRow.new_with_range(0, 20, 1)
        self.lb_sleep.set_title("Go to sleep at (%)")
        self.lb_sleep.set_subtitle("0 = never")
        self.lb_enabled.connect("notify::active", lambda *_: self.save_later("low_battery", self.lb_value))
        lb.add(self.lb_enabled)
        for r in (self.lb_eco, self.lb_sleep):
            r.connect("notify::value", lambda *_: self.save_later("low_battery", self.lb_value))
            lb.add(r)
        box.append(lb)

        self.bat_calib_group = Adw.PreferencesGroup(
            title="Calibration",
            description="Charges to 100%, runs the battery down, then charges it fully again, so the charge "
                        "reading is accurate. It takes several hours. Keep the charger plugged in and don't "
                        "use the laptop meanwhile. The 80% limit is switched off while it runs.")
        self.bat_calib_row = Adw.ActionRow(title="Battery calibration")
        self.bat_calib_btn = Gtk.Button(valign=Gtk.Align.CENTER)
        self.bat_calib_btn.connect("clicked", self.on_calibrate_clicked)
        self.bat_calib_row.add_suffix(self.bat_calib_btn)
        self.bat_calib_group.add(self.bat_calib_row)
        box.append(self.bat_calib_group)
        return scroller

    def ca_value(self):
        return {"enabled": self.ca_enabled.get_active(), "full": self.ca_full.get_active(),
                "low": self.ca_low.get_active(), "low_at": int(self.ca_low_at.get_value())}

    def lb_value(self):
        eco, sleep = int(self.lb_eco.get_value()), int(self.lb_sleep.get_value())
        return {"enabled": self.lb_enabled.get_active(), "eco_at": eco,
                "sleep_at": sleep if sleep < eco else max(0, eco - 1)}

    def draw_health(self, area, cr, w, h):
        fg = area.get_color()
        data = sorted((self.stats.get("battery_health") or {}).items())[-365:]
        x0, y0, gw, gh = 38, 8, w - 46, h - 28
        vals = [v for _, v in data]
        lo = min([80] + [v - 5 for v in vals]) // 5 * 5
        hi = 100 if not vals else max(100, max(vals))
        y = lambda v: y0 + gh - (v - lo) / (hi - lo) * gh  # noqa: E731
        n = max(1, len(data) - 1)
        x = lambda i: x0 + i / n * gw                      # noqa: E731
        labels = [(0, data[0][0][5:])] + ([(n, data[-1][0][5:])] if len(data) > 1 else []) if data else []
        draw_grid(cr, fg, x0, y0, gw, gh, {lo: f"{lo}%", hi: f"{hi}%"}, y, labels, x, h)
        if not data:
            cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.6)
            cr.move_to(x0 + 10, y0 + gh / 2)
            cr.show_text("No readings yet: the background service records one per day.")
            return
        cr.set_source_rgb(*LINE_COLOR)
        cr.set_line_width(2)
        for i, (_, v) in enumerate(data):
            (cr.move_to if i == 0 else cr.line_to)(x(i), y(v))
        cr.stroke()
        if len(data) == 1:
            cr.arc(x(0), y(vals[0]), 4, 0, 6.3)
            cr.fill()

    def refresh_battery(self):
        b, st = nc.battery_info(), self.cached("battery", 60, battery_settings)
        if b:
            state = BATTERY_STATUS.get(b["status"] or "", (b["status"] or "").lower())
            self.bat_charge.set_label("–" if b["capacity"] is None else f"{b['capacity']}% · {state}")
            self.bat_rate.set_label("–" if not b["watts"] else f"{b['watts']:.1f} W")
            left = b["energy_wh"] / b["watts"] if b["status"] == "Discharging" and b["watts"] and \
                b["energy_wh"] else None
            self.bat_left.set_label(fmt_hours(left) if left else
                                    ("–" if b["status"] == "Discharging" else "plugged in"))
            self.bat_health.set_label("–" if b["health"] is None else f"{b['health']}%")
            self.bat_cycles.set_label("–" if b["cycles"] is None else str(b["cycles"]))
            pw = self.stats.get("power_by_mode") or {}
            choices = nc.profile_choices()
            for key, (label, _) in self.bat_time_rows.items():
                label.get_parent().get_parent().get_parent().set_visible(key in choices)
                w = pw.get(key)
                label.set_label(f"about {fmt_hours(b['energy_wh'] / w)} ({w:.0f} W)" if w and b["energy_wh"]
                                else "not measured yet")
        temp = st["temp"] if st else None
        self.bat_temp.set_label("–" if temp is None or not -20000 < temp < 100000 else fmt_temp(temp))

        self.bat_missing.set_visible(st is None)
        has_limit = bool(st) and st["limit"] in (0, 1)
        has_calib = bool(st) and st["calibrate"] in (0, 1)
        self.bat_charging_group.set_visible(st is None or has_limit)
        self.bat_calib_group.set_visible(st is None or has_calib)
        self.bat_charging_group.set_sensitive(has_limit)
        self.bat_calib_group.set_sensitive(has_calib)
        self.updating = True
        self.bat_limit.set_active(has_limit and st["limit"] == 1)
        self.updating = False

        running = has_calib and st["calibrate"] == 1
        ac = nc.on_ac()
        self.bat_calib_running = running
        self.bat_calib_btn.set_label("Stop" if running else "Start")
        self.bat_calib_btn.set_css_classes(["destructive-action"] if running else ["suggested-action"])
        if running:
            self.bat_calib_row.set_subtitle("Running. Turn it off once the battery has emptied and filled up to 100% again.")
        elif ac is False:
            self.bat_calib_row.set_subtitle("Plug in the charger to start")
        else:
            self.bat_calib_row.set_subtitle("Not running")
        self.bat_calib_btn.set_sensitive(running or ac is not False)
        self.health_area.queue_draw()

    def on_limit_changed(self, row, _p):
        if not self.updating:
            on = row.get_active()
            self.run_helper(["battery", "limit", "on" if on else "off"],
                            "turn the charge limit " + ("on" if on else "off"))

    def on_calibrate_clicked(self, _btn):
        if self.bat_calib_running:
            self.run_helper(["battery", "calibrate", "stop"], "stop calibration")
            return
        self.confirm("Start battery calibration?",
                     "This takes several hours. Keep the charger plugged in and leave the laptop alone until "
                     "the battery has emptied and filled up to 100% again. Then come back here and press Stop.",
                     "Start calibration",
                     lambda: self.run_helper(["battery", "calibrate", "start"], "start calibration"))

    # ============================================================ Monitor

    def build_monitor_page(self):
        scroller, box = page_box()
        graph = Adw.PreferencesGroup(title="Temperatures, last 10 minutes")
        legend = Gtk.Box(spacing=16, margin_bottom=6)
        legend.append(Gtk.Label(label="● CPU", css_classes=["legend-cpu"]))
        legend.append(Gtk.Label(label="● GPU", css_classes=["legend-gpu"]))
        graph.set_header_suffix(legend)
        self.temp_area = Gtk.DrawingArea(content_height=190, hexpand=True)
        self.temp_area.set_draw_func(self.draw_temps)
        graph.add(Gtk.Frame(child=self.temp_area, css_classes=["graph-card"]))
        box.append(graph)

        cpu = Adw.PreferencesGroup(title="Processor")
        self.mon_cpu_temp = value_row(cpu, "Temperature")
        self.mon_cpu_use = value_row(cpu, "Usage")
        self.mon_cpu_freq = value_row(cpu, "Speed")
        self.mon_cpu_limits = value_row(cpu, "Power limits now", "Sustained / boost")
        self.mon_cpu_throttle = value_row(cpu, "Slowing down from heat?")
        box.append(cpu)

        gpu = Adw.PreferencesGroup(title="Graphics (NVIDIA)")
        self.mon_gpu_temp = value_row(gpu, "Temperature")
        self.mon_gpu_use = value_row(gpu, "Usage")
        self.mon_gpu_power = value_row(gpu, "Power draw")
        self.mon_gpu_throttle = value_row(gpu, "Holding back?")
        self.gpu_apps_row = Adw.ExpanderRow(title="Apps using the NVIDIA card",
                                            subtitle="These keep the card awake and use battery")
        gpu.add(self.gpu_apps_row)
        self.gpu_app_rows = []
        box.append(gpu)

        self.ssd_group = Adw.PreferencesGroup(title="Storage")
        self.ssd_rows = {}
        self.ssd_install = Adw.ActionRow(title="SSD health",
                                         subtitle="Install the free nvme-cli tool (from Ubuntu) to read it")
        self.ssd_install.add_suffix(button("Install", lambda: self.run_admin("install-nvme", "install nvme-cli")))
        self.ssd_group.add(self.ssd_install)
        box.append(self.ssd_group)

        system = Adw.PreferencesGroup(title="System")
        self.mon_sys_temp = value_row(system, "Inside the laptop", "Acer system sensor")
        self.mon_mem = value_row(system, "Memory used")
        self.mon_fans = {key: value_row(system, title) for key, title, _ in FANS}
        self.mon_dust = value_row(system, "Fans compared to when they were clean",
                                  "Same temperature, Auto fans. Faster over time usually means dust.")
        box.append(system)

        test = Adw.PreferencesGroup(title="Cooling test",
                                    description=f"Puts every CPU core under full load for {COOLING_TEST_SECONDS // 60} "
                                                "minutes and shows how the cooling copes. Close other apps first; "
                                                "the laptop gets hot and loud for a moment.")
        self.test_row = Adw.ActionRow(title="Cooling test")
        self.test_btn = button("Start", self.on_test_clicked, css="suggested-action")
        self.test_row.add_suffix(self.test_btn)
        test.add(self.test_row)
        self.test_progress = Gtk.ProgressBar(margin_top=8, visible=False)
        test.add(self.test_progress)
        self.test_result = Gtk.Label(wrap=True, xalign=0, margin_top=8, visible=False, css_classes=["test-result"])
        test.add(self.test_result)
        box.append(test)

        usage = Adw.PreferencesGroup(title="Usage, last 7 days")
        self.use_ac = value_row(usage, "Plugged in")
        self.use_bat = value_row(usage, "On battery")
        self.use_mode = value_row(usage, "Most used mode")
        self.use_temps = value_row(usage, "Average temperatures", "CPU / GPU")
        self.use_throttle = value_row(usage, "Times the CPU slowed down from heat")
        box.append(usage)
        return scroller

    def history(self):
        if self.state and self.state.get("history"):
            return self.state["history"]
        return list(self.local_history)

    def draw_temps(self, area, cr, w, h):
        fg = area.get_color()
        hist = self.history()
        x0, y0, gw, gh = 34, 8, w - 42, h - 26
        vals = [v for s in hist for v in s[1:] if v is not None]
        lo = 30 if not vals else min(30, int(min(vals) / 1000) // 10 * 10)
        hi = 100 if not vals else max(80, (int(max(vals) / 1000) // 10 + 1) * 10)
        y = lambda c: y0 + gh - (c - lo) / (hi - lo) * gh  # noqa: E731
        now = time.time()
        x = lambda t: x0 + gw - (now - t) / 600 * gw        # noqa: E731
        draw_grid(cr, fg, x0, y0, gw, gh, {c: f"{c}°" for c in range(lo, hi + 1, 10) if c % 20 == 0}, y,
                  [(now - 600, "-10 min"), (now - 300, "-5 min"), (now, "now")], x, h)
        thr = self.cfg["alerts"]["threshold"]
        if self.cfg["alerts"]["enabled"] and lo <= thr <= hi:
            cr.set_source_rgba(0.88, 0.11, 0.14, 0.6)
            cr.set_dash([4, 4])
            cr.move_to(x0, y(thr))
            cr.line_to(x0 + gw, y(thr))
            cr.stroke()
            cr.set_dash([])
        for idx, color in ((1, CPU_COLOR), (2, GPU_COLOR)):
            pts = [(s[0], s[idx]) for s in hist if s[idx] is not None and now - s[0] <= 600]
            if len(pts) < 2:
                continue
            cr.set_source_rgb(*color)
            cr.set_line_width(2)
            cr.move_to(x(pts[0][0]), y(pts[0][1] / 1000))
            for t, v in pts[1:]:
                cr.line_to(x(t), y(v / 1000))
            cr.stroke()

    def refresh_monitor(self, cpu_t, gpu_t, sys_t):
        self.local_history.append([round(time.time()), cpu_t, gpu_t])
        self.temp_area.queue_draw()
        st = self.state or {}
        self.mon_cpu_temp.set_label(fmt_temp(cpu_t))
        use = self.cpu.sample()
        self.mon_cpu_use.set_label("–" if use is None else f"{use:.0f}%")
        f = cpu_freq_ghz()
        self.mon_cpu_freq.set_label("–" if f is None else f"{f:.1f} GHz")
        pl1, pl2 = nc.rapl_limits()
        self.mon_cpu_limits.set_label("–" if pl1 is None else f"{pl1:.0f} W / {pl2:.0f} W")
        self.mon_cpu_throttle.set_label("–" if not self.state else ("yes, right now" if st.get("cpu_throttling") else "no"))
        self.mon_gpu_temp.set_label(fmt_temp(gpu_t))
        awake = nvidia_gpu_awake()
        g = st.get("gpu_throttling")
        self.mon_gpu_throttle.set_label("–" if not self.state or not awake else (f"yes: {g}" if g else "no"))
        if awake is None:
            self.mon_gpu_use.set_label("not found")
            self.mon_gpu_power.set_label("–")
        elif not awake:
            self.gpu_stats = None
            self.mon_gpu_use.set_label("sleeping")
            self.mon_gpu_power.set_label("saving power")
            self.show_gpu_apps([])
        else:
            if self.stack.get_visible_child_name() == "monitor":
                self.query_gpu()            # nvidia-smi only while you're looking at it
            if self.gpu_stats:
                self.mon_gpu_use.set_label(self.gpu_stats[0])
                self.mon_gpu_power.set_label(self.gpu_stats[1])
            if time.time() - self.last_gpu_apps > 10 and self.stack.get_visible_child_name() == "monitor":
                self.last_gpu_apps = time.time()
                self.query_gpu_apps()

        ssd_health = {d["dev"]: d for d in (st.get("ssd") or [])}
        for dev, model, temp in ssd_list():
            if dev not in self.ssd_rows:
                row = Adw.ActionRow(title=model)
                lab = Gtk.Label(css_classes=["numeric"])
                row.add_suffix(lab)
                self.ssd_group.add(row)
                self.ssd_rows[dev] = (row, lab)
            row, lab = self.ssd_rows[dev]
            h = ssd_health.get(dev)
            lab.set_label(fmt_temp(temp))
            if h:
                used = h.get("used_pct")
                row.set_subtitle(f"Health {100 - used}% · {h['written_tb']} TB written"
                                 + (" · WARNING from the drive" if h.get("warning") else "")
                                 if used is not None else f"{h['written_tb']} TB written")
            else:
                row.set_subtitle(dev)
        self.ssd_install.set_visible(not GLib.find_program_in_path("nvme") and not ROOT)

        self.mon_sys_temp.set_label(fmt_temp(sys_t))
        mem = memory()
        self.mon_mem.set_label("–" if not mem else f"{mem[0]:.1f} of {mem[1]:.1f} GB")
        for (key, _, _), rpm in zip(FANS, nc.fan_rpms()):
            self.mon_fans[key].set_label("–" if rpm is None else f"{rpm} RPM")
        rise = st.get("dust_rise_pct")
        weeks = len([1 for v in (self.stats.get("dust") or {}).values() if v.get("n", 0) >= 30])
        self.mon_dust.set_label(f"{rise}% faster: time to clean" if rise else
                                ("about the same" if weeks >= 3 else f"learning ({weeks} of 3 weeks)"))
        self.refresh_usage()

    def refresh_usage(self):
        days = self.stats.get("days") or {}
        last7 = [days[k] for k in sorted(days)[-7:]]
        ac = sum(d.get("ac", 0) for d in last7) / 3600
        bat = sum(d.get("bat", 0) for d in last7) / 3600
        modes = collections.Counter()
        for d in last7:
            modes.update(d.get("modes", {}))
        n = sum(d.get("n", 0) for d in last7)
        self.use_ac.set_label(fmt_hours(ac) if last7 else "–")
        self.use_bat.set_label(fmt_hours(bat) if last7 else "–")
        self.use_mode.set_label(mode_name(modes.most_common(1)[0][0]) if modes else "–")
        self.use_temps.set_label(f"{sum(d['cpu_sum'] for d in last7) / n:.0f} °C / "
                                 f"{sum(d['gpu_sum'] for d in last7) / n:.0f} °C" if n else "–")
        th = self.stats.get("throttle") or {}
        self.use_throttle.set_label(str(sum(th[k] for k in sorted(th)[-7:])) if self.stats else "–")

    def query_gpu(self):
        if self.gpu_query_running or not GLib.find_program_in_path("nvidia-smi"):
            return
        self.gpu_query_running = True

        def done(out):
            self.gpu_query_running = False
            parts = [p.strip() for p in (out or "").split("\n")[0].split(",")]
            if len(parts) == 2:
                def num(s, unit):
                    try:
                        return f"{float(s):.0f}{unit}"
                    except ValueError:
                        return "–"
                self.gpu_stats = (num(parts[0], "%"), num(parts[1], " W"))
        self.run_async(["nvidia-smi", "--query-gpu=utilization.gpu,power.draw", "--format=csv,noheader,nounits"],
                       done)

    def query_gpu_apps(self):
        if not GLib.find_program_in_path("nvidia-smi"):
            return

        def done(out):
            apps = []
            in_table = False
            for line in (out or "").splitlines():
                if "Processes:" in line:
                    in_table = True
                    continue
                m = re.match(r"\|\s+\d+\s+\S+\s+\S+\s+(\d+)\s+(\S+)\s+(.+?)\s+(\d+MiB)\s*\|", line) if in_table else None
                if m:
                    pid, kind, name, mem = m.groups()
                    real = nc.read(f"/proc/{pid}/comm") or os.path.basename(name)
                    apps.append((real, kind, mem))
            self.show_gpu_apps(apps)
        self.run_async(["nvidia-smi"], done)

    def show_gpu_apps(self, apps):
        if apps == self.gpu_apps:
            return
        self.gpu_apps = apps
        for r in self.gpu_app_rows:
            self.gpu_apps_row.remove(r)
        self.gpu_app_rows = []
        for name, kind, mem in apps:
            r = Adw.ActionRow(title=name, subtitle="graphics" if kind == "G" else "compute")
            r.add_suffix(Gtk.Label(label=mem, css_classes=["numeric"]))
            self.gpu_apps_row.add_row(r)
            self.gpu_app_rows.append(r)
        hint = " · In Hybrid graphics mode most of these would use the Intel graphics instead" \
            if apps and self.gpu_mode == "nvidia" else ""
        self.gpu_apps_row.set_subtitle(f"{len(apps)} app(s) keeping the card awake{hint}" if apps
                                       else "None, or the card is asleep")

    def on_test_clicked(self):
        if self.cooling.running:
            self.cooling.stop()
            self.test_btn.set_label("Start")
            self.test_progress.set_visible(False)
            self.test_row.set_subtitle("Stopped")
            return

        def tick(frac, s, left):
            self.test_progress.set_fraction(frac)
            self.test_row.set_subtitle(f"{int(left)} s left · CPU {fmt_temp(s['cpu'])} · "
                                       + " · ".join(f"{r} RPM" for r in s["rpm"] if r))

        def done(r):
            self.test_btn.set_label("Start")
            self.test_progress.set_visible(False)
            self.test_row.set_subtitle("Done")
            lines = [f"Peak CPU temperature: {fmt_temp(r['cpu_peak'])}"]
            if r["rpm_peak"]:
                lines.append(f"Fans up to {r['rpm_peak']} RPM")
            if r["f_early"] and r["f_late"]:
                lines.append(f"CPU speed: {r['f_early']:.1f} GHz at the start, {r['f_late']:.1f} GHz at the end"
                             + (f" ({r['drop']}% lower)" if r["drop"] and r["drop"] > 0 else ""))
            if r["throttles"] is not None:
                lines.append(f"Times the CPU touched its heat limit: {r['throttles']}")
            lines.append(r["verdict"])
            self.test_result.set_label("\n".join(lines))
            self.test_result.set_visible(True)

        self.test_result.set_visible(False)
        self.test_progress.set_fraction(0)
        self.test_progress.set_visible(True)
        self.test_btn.set_label("Stop")
        self.cooling.start(tick, done)

    # ============================================================ Automation

    def build_automation_page(self):
        scroller, box = page_box()
        self.service_group = Adw.PreferencesGroup()
        self.service_row = Adw.ActionRow(title="Background service")
        self.service_label = Gtk.Label(css_classes=["numeric"])
        self.service_row.add_suffix(self.service_label)
        self.service_group.add(self.service_row)
        box.append(self.service_group)

        g = Adw.PreferencesGroup(title="Auto-switch modes",
                                 description="Changes the performance mode for you. Order: low battery, then a "
                                             "running app or game, then the schedule, then an external monitor, "
                                             "then plugged in / on battery. Picking a mode yourself still works: "
                                             "auto-switch only acts on the next change.")
        self.auto_enabled = Adw.SwitchRow(title="Auto-switch modes")
        self.auto_enabled.connect("notify::active", lambda *_: self.save_auto())
        g.add(self.auto_enabled)
        self.auto_ac = Combo("When plugged in", mode_items(), self.save_auto)
        self.auto_bat = Combo("On battery", mode_items(), self.save_auto)
        g.add(self.auto_ac.row)
        g.add(self.auto_bat.row)
        self.auto_monitor = Adw.SwitchRow(title="Different mode with an external monitor",
                                          subtitle="Only while plugged in")
        self.auto_monitor.connect("notify::active", lambda *_: self.save_auto())
        g.add(self.auto_monitor)
        self.auto_monitor_mode = Combo("Mode with an external monitor", mode_items(), self.save_auto)
        g.add(self.auto_monitor_mode.row)
        self.auto_now = value_row(g, "Right now")
        box.append(g)

        g = Adw.PreferencesGroup(title="Games and apps",
                                 description="Steam games are found automatically. Add other games, and rules "
                                             "for apps, by their program name (as shown in System Monitor).")
        self.auto_games = Adw.SwitchRow(title="Switch mode while a game runs")
        self.auto_games.connect("notify::active", lambda *_: self.save_auto())
        g.add(self.auto_games)
        self.auto_game_mode = Combo("Mode for games", mode_items(), self.save_auto)
        g.add(self.auto_game_mode.row)
        self.auto_game_list = Adw.EntryRow(title="Other games (program names, separated by commas)",
                                           show_apply_button=True)
        self.auto_game_list.connect("apply", lambda *_: self.save_auto())
        g.add(self.auto_game_list)
        box.append(g)
        self.rules_group = Adw.PreferencesGroup(title="App rules",
                                                description="Example: blender → Performance, zoom → Quiet.")
        self.rule_name = Adw.EntryRow(title="Program name")
        self.rule_mode = Combo("Mode", mode_items(), lambda: None)
        self.rules_group.add(self.rule_name)
        self.rules_group.add(self.rule_mode.row)
        add_row = Adw.ActionRow(title="")
        add_row.add_suffix(button("Add rule", self.add_rule, css="suggested-action"))
        self.rules_group.add(add_row)
        box.append(self.rules_group)

        g = Adw.PreferencesGroup(title="Schedule",
                                 description="A mode for certain hours, every day: for example Quiet at night. "
                                             "Works even when auto-switch is off.")
        self.sched_enabled = Adw.SwitchRow(title="Schedule")
        self.sched_enabled.connect("notify::active", lambda *_: self.save_sched())
        g.add(self.sched_enabled)
        self.sched_start = Adw.EntryRow(title="From (HH:MM)", show_apply_button=True)
        self.sched_end = Adw.EntryRow(title="Until (HH:MM)", show_apply_button=True)
        for r in (self.sched_start, self.sched_end):
            r.connect("apply", lambda *_: self.save_sched())
            g.add(r)
        self.sched_mode = Combo("Mode", mode_items(), self.save_sched)
        g.add(self.sched_mode.row)
        box.append(g)

        g = Adw.PreferencesGroup(title="Battery saver",
                                 description="Only while you're on battery. Everything goes back when you plug in.")
        self.saver_enabled = Adw.SwitchRow(title="Battery saver")
        self.saver_refresh = Adw.SwitchRow(title="Lower the laptop screen to 60 Hz",
                                           subtitle="Done by the top-bar icon, so it needs to be running")
        self.saver_turbo = Adw.SwitchRow(title="Turn off CPU Turbo Boost", subtitle="Cooler and quieter, a bit slower")
        self.saver_dim = Adw.SwitchRow(title="Dim the screen")
        self.saver_dim_pct = Adw.SpinRow.new_with_range(10, 60, 5)
        self.saver_dim_pct.set_title("Dim by (%)")
        self.saver_deep = Adw.SwitchRow(title="Extra power saving",
                                        subtitle="PCIe, USB and audio power saving (mice, keyboards and "
                                                 "controllers are left alone)")
        for r in (self.saver_enabled, self.saver_refresh, self.saver_turbo, self.saver_dim, self.saver_deep):
            r.connect("notify::active", lambda *_: self.save_later("battery_saver", self.saver_value))
        self.saver_dim_pct.connect("notify::value", lambda *_: self.save_later("battery_saver", self.saver_value))
        for r in (self.saver_enabled, self.saver_refresh, self.saver_turbo, self.saver_dim, self.saver_dim_pct,
                  self.saver_deep):
            g.add(r)
        box.append(g)

        g = Adw.PreferencesGroup(title="Gaming")
        self.dnd_row = Adw.SwitchRow(title="Do Not Disturb while gaming",
                                     subtitle="No notification pop-ups while a game or the Gaming preset runs")
        self.dnd_row.connect("notify::active", lambda *_: self.save_later("dnd_gaming", self.dnd_row.get_active, 100))
        g.add(self.dnd_row)
        box.append(g)

        g = Adw.PreferencesGroup(title="Alerts",
                                 description="Notifications from the top-bar icon.")
        self.alert_enabled = Adw.SwitchRow(title="When the CPU or GPU gets too hot")
        self.alert_threshold = Adw.SpinRow.new_with_range(70, 100, 1)
        self.alert_threshold.set_title("Too hot means (°C)")
        self.alert_throttle = Adw.SwitchRow(title="When the CPU or GPU slows down to protect itself")
        self.alert_dust = Adw.SwitchRow(title="When the fans look dusty", subtitle="At most once a week")
        for r in (self.alert_enabled, self.alert_throttle, self.alert_dust):
            r.connect("notify::active", lambda *_: self.save_later("alerts", self.alerts_value))
        self.alert_threshold.connect("notify::value", lambda *_: self.save_later("alerts", self.alerts_value))
        for r in (self.alert_enabled, self.alert_threshold, self.alert_throttle, self.alert_dust):
            g.add(r)
        box.append(g)
        return scroller

    def rebuild_rules(self):
        for r in self.rule_rows:
            self.rules_group.remove(r)
        self.rule_rows = []
        for i, rule in enumerate(self.cfg["auto_switch"]["app_rules"]):
            row = Adw.ActionRow(title=rule["app"], subtitle=mode_name(nc.fallback_mode(rule["mode"]) or rule["mode"]))
            row.add_suffix(button("Remove", lambda i=i: self.remove_rule(i), icon="user-trash-symbolic"))
            self.rules_group.add(row)
            self.rule_rows.append(row)

    def add_rule(self):
        name = self.rule_name.get_text().strip()
        rules = [r for r in self.cfg["auto_switch"]["app_rules"] if r["app"].lower() != name.lower()]
        rules.append({"app": name, "mode": self.rule_mode.get()})     # same app again: replaces its rule
        a = dict(self.auto_value(), app_rules=rules)
        try:
            nc.validate_section("auto_switch", a)
        except ValueError as e:
            self.toasts.add_toast(Adw.Toast(title=f"Not added: {e}", timeout=5))
            return
        self.rule_name.set_text("")
        self.run_helper(["settings", json.dumps({"auto_switch": a})], "add the rule")

    def remove_rule(self, i):
        rules = list(self.cfg["auto_switch"]["app_rules"])
        rules.pop(i)
        self.run_helper(["settings", json.dumps({"auto_switch": dict(self.auto_value(), app_rules=rules)})],
                        "remove the rule")

    def auto_value(self):
        games = [g.strip() for g in self.auto_game_list.get_text().split(",") if g.strip()]
        return {"enabled": self.auto_enabled.get_active(), "ac_mode": self.auto_ac.get(),
                "battery_mode": self.auto_bat.get(), "games_enabled": self.auto_games.get_active(),
                "game_mode": self.auto_game_mode.get(), "games": games,
                "app_rules": self.cfg["auto_switch"]["app_rules"],
                "monitor_enabled": self.auto_monitor.get_active(), "monitor_mode": self.auto_monitor_mode.get()}

    def save_auto(self):
        if self.updating:
            return
        self.update_settings_sensitivity()
        try:
            nc.validate_section("auto_switch", self.auto_value())
        except ValueError as e:
            self.toasts.add_toast(Adw.Toast(title=f"Not saved: {e}", timeout=5))
            return
        self.save_later("auto_switch", self.auto_value, delay=150)

    def sched_value(self):
        return {"enabled": self.sched_enabled.get_active(), "start": self.sched_start.get_text().strip(),
                "end": self.sched_end.get_text().strip(), "mode": self.sched_mode.get()}

    def save_sched(self):
        if self.updating:
            return
        self.update_settings_sensitivity()
        try:
            nc.validate_section("schedule", self.sched_value())
        except ValueError as e:
            self.toasts.add_toast(Adw.Toast(title=f"Schedule not saved: {e}", timeout=5))
            return
        self.save_later("schedule", self.sched_value, delay=150)

    def saver_value(self):
        return {"enabled": self.saver_enabled.get_active(), "low_refresh": self.saver_refresh.get_active(),
                "no_turbo": self.saver_turbo.get_active(), "dim": self.saver_dim.get_active(),
                "dim_pct": int(self.saver_dim_pct.get_value()), "deep": self.saver_deep.get_active()}

    def alerts_value(self):
        return {"enabled": self.alert_enabled.get_active(), "threshold": int(self.alert_threshold.get_value()),
                "throttle": self.alert_throttle.get_active(), "dust": self.alert_dust.get_active()}

    def refresh_automation(self):
        st = self.state
        self.service_label.set_label("running" if st else "not running")
        self.service_row.set_subtitle(
            "Runs auto-switch, schedules, fan curves, battery saver, power limits and stats" if st else
            "Automation is paused. Use System → Maintenance → Repair.")
        a = self.cfg["auto_switch"]
        reason = st.get("auto_reason") if st else None
        if nc.active_preset(self.cfg):
            self.auto_now.set_label("paused (a preset is on)")
        elif reason:
            self.auto_now.set_label(f"{reason} → {mode_name(self.current_profile())}")
        else:
            self.auto_now.set_label("off" if not a["enabled"] else "waiting")
        if st and st.get("errors"):
            for k, msg in st["errors"].items():
                key = f"{k}-{msg}"
                if key not in self.shown_errors:
                    self.shown_errors.add(key)
                    self.toasts.add_toast(Adw.Toast(title=f"{k}: {msg}", timeout=6))

    # ============================================================ System

    def build_system_page(self):
        scroller, box = page_box()
        g = Adw.PreferencesGroup(title="Graphics mode",
                                 description="Which graphics card your laptop uses. Restart after switching.")
        self.gpu_combo = Adw.ComboRow(title="Graphics", model=Gtk.StringList.new([m[1] for m in GPU_MODES]))
        self.gpu_combo.connect("notify::selected", self.on_gpu_combo)
        self.gpu_apply = button("Switch", self.on_gpu_apply, css="suggested-action")
        self.gpu_apply.set_sensitive(False)
        self.gpu_combo.add_suffix(self.gpu_apply)
        g.add(self.gpu_combo)
        box.append(g)

        g = Adw.PreferencesGroup(title="CPU power limits",
                                 description="Caps how much power the processor may draw. Lower limits mean a "
                                             "cooler, quieter laptop and less speed. They stay applied in every "
                                             "mode until you turn this off (a preset's own limits win while it's on).")
        self.pl_enabled = Adw.SwitchRow(title="Custom power limits")
        self.pl_enabled.connect("notify::active", lambda *_: self.save_later("power_limits", self.pl_value))
        g.add(self.pl_enabled)
        self.pl1 = Adw.SpinRow.new_with_range(10, 80, 1)
        self.pl1.set_title("Sustained power (W)")
        self.pl1.set_subtitle("What the CPU can draw for a long time")
        self.pl2 = Adw.SpinRow.new_with_range(15, 140, 1)
        self.pl2.set_title("Boost power (W)")
        self.pl2.set_subtitle("Short bursts, for a few seconds")
        for r in (self.pl1, self.pl2):
            r.connect("notify::value", lambda *_: self.save_later("power_limits", self.pl_value))
            g.add(r)
        self.pl_now = value_row(g, "Limits right now", "Sustained / boost")
        box.append(g)

        g = Adw.PreferencesGroup(title="Privacy")
        self.mic_row = Adw.SwitchRow(title="Microphone on")
        self.mic_row.connect("notify::active", self.on_mic)
        self.cam_row = Adw.SwitchRow(title="Webcam on", subtitle="Off until you turn it back on, or restart")
        self.cam_row.connect("notify::active", self.on_cam)
        g.add(self.mic_row)
        g.add(self.cam_row)
        box.append(g)

        g = Adw.PreferencesGroup(title="In-game overlay (MangoHud)",
                                 description="Shows FPS, temperatures and fan speed on top of your games. Works "
                                             "with Vulkan games, which includes most Steam and Proton games. "
                                             "Right Shift + F12 hides it in a game.")
        self.mango_install = Adw.ActionRow(title="MangoHud isn't installed",
                                           subtitle="Free, from Ubuntu's own software repositories")
        self.mango_install.add_suffix(button("Install", lambda: self.run_admin("install-mangohud", "install MangoHud"),
                                             css="suggested-action"))
        g.add(self.mango_install)
        self.mango_row = Adw.SwitchRow(title="Show the overlay in games",
                                       subtitle="Takes effect after you log out and back in")
        self.mango_row.connect("notify::active", self.on_mango)
        g.add(self.mango_row)
        box.append(g)

        g = Adw.PreferencesGroup(title="App")
        self.theme = Combo("Look", THEMES, self.on_ui_changed)
        self.accent = Combo("Accent colour", ACCENT_NAMES, self.on_ui_changed)
        self.close_tray = Adw.SwitchRow(title="Closing the window keeps it in the top bar")
        self.close_tray.connect("notify::active", lambda *_: self.on_ui_changed())
        self.startup = Combo("Mode when the laptop starts", [("last", "Keep the last mode")] + mode_items(),
                             lambda: self.save_later("startup_mode", self.startup.get, 100))
        for r in (self.theme.row, self.accent.row, self.close_tray, self.startup.row):
            g.add(r)
        box.append(g)

        g = Adw.PreferencesGroup(title="Settings")
        r = Adw.ActionRow(title="Back up or move your settings")
        r.add_suffix(button("Export…", self.export_settings))
        r.add_suffix(button("Import…", self.import_settings))
        g.add(r)
        r = Adw.ActionRow(title="Reset all settings", subtitle="Back to how Nitro Control started; fans go to Auto")
        r.add_suffix(button("Reset", lambda: self.confirm(
            "Reset all settings?", "Presets, rules, schedules, curves and alerts go back to the defaults.",
            "Reset", lambda: self.run_helper(["reset"], "reset the settings")), css="destructive-action"))
        g.add(r)
        box.append(g)

        g = Adw.PreferencesGroup(title="Maintenance",
                                 description="These need your password, because they install or remove software.")
        for title, sub, cmd, label in (
                ("Repair", "Reinstall Nitro Control and restart its background service", "repair", "Repair"),
                ("Fan control", "Test the fans and turn fan control on", "fan-control", "Run"),
                ("Battery settings driver", "Install or rebuild the driver for the 80% limit and calibration",
                 "battery-driver", "Install")):
            r = Adw.ActionRow(title=title, subtitle=sub)
            r.add_suffix(button(label, lambda c=cmd, t=title: self.run_admin(c, t.lower())))
            g.add(r)
        r = Adw.ActionRow(title="Uninstall Nitro Control",
                          subtitle="Removes the app, the service, the top-bar icon and the battery driver")
        r.add_suffix(button("Uninstall", self.on_uninstall, css="destructive-action"))
        g.add(r)
        box.append(g)
        return scroller

    def pl_value(self):
        pl1, pl2 = int(self.pl1.get_value()), int(self.pl2.get_value())
        return {"enabled": self.pl_enabled.get_active(), "pl1": pl1, "pl2": max(pl1, pl2)}

    def refresh_system(self):
        pl1, pl2 = nc.rapl_limits()
        self.pl_now.set_label("–" if pl1 is None else f"{pl1:.0f} W / {pl2:.0f} W")
        self.updating = True
        cam = nc.camera_enabled()
        self.cam_row.set_visible(cam is not None)
        self.cam_row.set_active(bool(cam))
        has_mango = bool(GLib.find_program_in_path("mangohud"))
        self.mango_install.set_visible(not has_mango)
        self.mango_row.set_sensitive(has_mango)
        self.mango_row.set_active(os.path.exists(MANGOHUD_ENV))
        self.updating = False
        self.refresh_mic()

    def refresh_mic(self):
        def done(out):
            self.updating = True
            self.mic_row.set_visible(out is not None)
            self.mic_row.set_active(out is not None and "MUTED" not in out)
            self.updating = False
        if not ROOT:
            self.run_async(["wpctl", "get-volume", "@DEFAULT_AUDIO_SOURCE@"], done)
        else:
            self.mic_row.set_visible(False)

    def on_mic(self, row, _p):
        if not self.updating:
            self.run_async(["wpctl", "set-mute", "@DEFAULT_AUDIO_SOURCE@", "0" if row.get_active() else "1"],
                           lambda _o: None)

    def on_cam(self, row, _p):
        if not self.updating:
            self.run_helper(["camera", "on" if row.get_active() else "off"],
                            "turn the webcam " + ("on" if row.get_active() else "off"))

    def on_mango(self, row, _p):
        if self.updating:
            return
        try:
            if row.get_active():
                os.makedirs(os.path.dirname(MANGOHUD_ENV), exist_ok=True)
                with open(MANGOHUD_ENV, "w") as f:
                    f.write("# Made by Nitro Control: show the MangoHud overlay in Vulkan games.\nMANGOHUD=1\n")
                if not os.path.exists(MANGOHUD_CONF):
                    os.makedirs(os.path.dirname(MANGOHUD_CONF), exist_ok=True)
                    with open(MANGOHUD_CONF, "w") as f:
                        f.write(MANGOHUD_DEFAULT_CONF)
                self.toasts.add_toast(Adw.Toast(title="Overlay on. Log out and back in to start using it.", timeout=6))
            elif os.path.exists(MANGOHUD_ENV):
                os.unlink(MANGOHUD_ENV)
                self.toasts.add_toast(Adw.Toast(title="Overlay off after you log out and back in.", timeout=6))
        except OSError as e:
            self.fail("change the overlay", str(e))

    def on_ui_changed(self):
        if self.updating:
            return
        self.ui.update(theme=self.theme.get(), accent=self.accent.get(), close_to_tray=self.close_tray.get_active())
        try:
            nc.save_ui(self.ui)
        except OSError as e:
            self.fail("save the look", str(e))
        self.get_application().apply_look(self.ui)

    def export_settings(self):
        dialog = Gtk.FileDialog(title="Export settings", initial_name="nitro-control-settings.json")

        def done(d, res):
            try:
                f = d.save_finish(res)
            except GLib.Error:
                return
            data = {"nitro_control_settings": 1, **{k: self.cfg[k] for k in nc.USER_SECTIONS}}
            try:
                f.replace_contents(json.dumps(data, indent=2).encode(), None, False,
                                   Gio.FileCreateFlags.REPLACE_DESTINATION, None)
                self.toasts.add_toast(Adw.Toast(title=f"Settings saved to {f.get_basename()}", timeout=4))
            except GLib.Error as e:
                self.fail("export the settings", e.message)
        dialog.save(self, None, done)

    def import_settings(self):
        dialog = Gtk.FileDialog(title="Import settings")

        def done(d, res):
            try:
                f = d.open_finish(res)
                ok, data, _ = f.load_contents(None)
                raw = json.loads(data.decode())
            except (GLib.Error, ValueError, UnicodeDecodeError):
                self.fail("import the settings", "that isn't a Nitro Control settings file")
                return
            if not isinstance(raw, dict) or not raw.get("nitro_control_settings"):
                self.fail("import the settings", "that isn't a Nitro Control settings file")
                return
            changes = {}
            for k in nc.USER_SECTIONS:
                if k in raw:
                    try:
                        changes[k] = nc.validate_section(k, raw[k])
                    except ValueError:
                        pass
            if not changes:
                self.fail("import the settings", "nothing usable in that file")
                return
            self.run_helper(["settings", json.dumps(changes)], "import the settings",
                            on_ok=lambda: self.toasts.add_toast(Adw.Toast(title="Settings imported", timeout=4)))
        dialog.open(self, None, done)

    def on_uninstall(self):
        self.confirm("Uninstall Nitro Control?",
                     "Fans go back to Auto, power limits and battery saver are undone, and everything Nitro Control "
                     "installed is removed. The 80% charge limit stays as it is.",
                     "Uninstall",
                     lambda: self.run_admin("uninstall", "uninstall", on_ok=lambda: GLib.timeout_add_seconds(
                         3, lambda: self.get_application().quit())), destructive=True)

    def query_gpu_mode(self):
        if ROOT:
            self.gpu_mode = nc.read(ROOT + "/prime-mode") or "nvidia"
            self.show_gpu_mode()
            return
        if not GLib.find_program_in_path("prime-select"):
            self.gpu_combo.set_sensitive(False)
            self.gpu_combo.set_subtitle("Not available on this system")
            return

        def done(out):
            self.gpu_mode = (out or "").strip()
            self.show_gpu_mode()
        self.run_async(["prime-select", "query"], done)

    def show_gpu_mode(self):
        keys = [m[0] for m in GPU_MODES]
        self.updating = True
        if self.gpu_mode in keys:
            self.gpu_combo.set_selected(keys.index(self.gpu_mode))
        self.updating = False
        self.on_gpu_combo()

    def on_gpu_combo(self, *_):
        key, name, desc = GPU_MODES[self.gpu_combo.get_selected()]
        current = next((m[1] for m in GPU_MODES if m[0] == self.gpu_mode), self.gpu_mode or "unknown")
        self.gpu_combo.set_subtitle(f"{desc}. In use now: {current}")
        self.gpu_apply.set_sensitive(bool(self.gpu_mode) and key != self.gpu_mode)

    def on_gpu_apply(self):
        key, name, _ = GPU_MODES[self.gpu_combo.get_selected()]

        def go():
            self.gpu_apply.set_sensitive(False)
            self.toasts.add_toast(Adw.Toast(title=f"Switching to {name}… this can take a minute", timeout=4))
            self.run_helper(["gpu", key], f"switch graphics to {name}", on_ok=lambda: (
                setattr(self, "gpu_mode", key), self.show_gpu_mode(),
                self.toasts.add_toast(Adw.Toast(title=f"Switched to {name}. Restart your laptop to use it.",
                                                timeout=8))))
        self.confirm(f"Switch graphics to {name}?",
                     "Save your work first: the change takes effect after you restart the laptop.", "Switch", go)

    # ============================================================ settings widgets

    def load_settings_widgets(self):
        c = self.cfg
        self.updating = True
        a = c["auto_switch"]
        self.auto_enabled.set_active(a["enabled"])
        self.auto_ac.set(nc.fallback_mode(a["ac_mode"]) or a["ac_mode"])
        self.auto_bat.set(nc.fallback_mode(a["battery_mode"]) or a["battery_mode"])
        self.auto_games.set_active(a["games_enabled"])
        self.auto_game_mode.set(nc.fallback_mode(a["game_mode"]) or a["game_mode"])
        self.auto_game_list.set_text(", ".join(a["games"]))
        self.auto_monitor.set_active(a["monitor_enabled"])
        self.auto_monitor_mode.set(nc.fallback_mode(a["monitor_mode"]) or a["monitor_mode"])
        s = c["schedule"]
        self.sched_enabled.set_active(s["enabled"])
        self.sched_start.set_text(s["start"])
        self.sched_end.set_text(s["end"])
        self.sched_mode.set(nc.fallback_mode(s["mode"]) or s["mode"])
        s = c["battery_saver"]
        self.saver_enabled.set_active(s["enabled"])
        self.saver_refresh.set_active(s["low_refresh"])
        self.saver_turbo.set_active(s["no_turbo"])
        self.saver_dim.set_active(s["dim"])
        self.saver_dim_pct.set_value(s["dim_pct"])
        self.saver_deep.set_active(s["deep"])
        self.dnd_row.set_active(c["dnd_gaming"])
        al = c["alerts"]
        self.alert_enabled.set_active(al["enabled"])
        self.alert_threshold.set_value(al["threshold"])
        self.alert_throttle.set_active(al["throttle"])
        self.alert_dust.set_active(al["dust"])
        ca = c["charge_alerts"]
        self.ca_enabled.set_active(ca["enabled"])
        self.ca_full.set_active(ca["full"])
        self.ca_low.set_active(ca["low"])
        self.ca_low_at.set_value(ca["low_at"])
        lb = c["low_battery"]
        self.lb_enabled.set_active(lb["enabled"])
        self.lb_eco.set_value(lb["eco_at"])
        self.lb_sleep.set_value(lb["sleep_at"])
        p = c["power_limits"]
        self.pl_enabled.set_active(p["enabled"])
        self.pl1.set_value(p["pl1"])
        self.pl2.set_value(p["pl2"])
        self.split_row.set_active(c["fan_curve_split"])
        self.startup.set(c["startup_mode"])
        for key in ("cpu", "gpu"):
            if key not in self.pending_fan:
                self.fan_scales[key].set_value(c["fan_custom"][key])
        self.theme.set(self.ui["theme"])
        self.accent.set(self.ui["accent"])
        self.close_tray.set_active(self.ui["close_to_tray"])
        self.updating = False
        if "fan_curve" not in self.pending:
            self.curve_cpu.load(c["fan_curve"])
        if "fan_curve_gpu" not in self.pending:
            self.curve_gpu.load(c["fan_curve_gpu"])
        self.rebuild_rules()
        self.update_settings_sensitivity()

    def update_settings_sensitivity(self):
        on = self.auto_enabled.get_active()
        for r in (self.auto_ac.row, self.auto_bat.row, self.auto_monitor, self.auto_games, self.rules_group):
            r.set_sensitive(on)
        self.auto_monitor_mode.row.set_sensitive(on and self.auto_monitor.get_active())
        games = on and self.auto_games.get_active()
        self.auto_game_mode.row.set_sensitive(games)
        self.auto_game_list.set_sensitive(games)
        for r in (self.sched_start, self.sched_end, self.sched_mode.row):
            r.set_sensitive(self.sched_enabled.get_active())
        se = self.saver_enabled.get_active()
        for r in (self.saver_refresh, self.saver_turbo, self.saver_dim, self.saver_deep):
            r.set_sensitive(se)
        self.saver_dim_pct.set_sensitive(se and self.saver_dim.get_active())
        self.alert_threshold.set_sensitive(self.alert_enabled.get_active())
        for r in (self.ca_full, self.ca_low):
            r.set_sensitive(self.ca_enabled.get_active())
        self.ca_low_at.set_sensitive(self.ca_enabled.get_active() and self.ca_low.get_active())
        for r in (self.lb_eco, self.lb_sleep):
            r.set_sensitive(self.lb_enabled.get_active())
        self.pl1.set_sensitive(self.pl_enabled.get_active())
        self.pl2.set_sensitive(self.pl_enabled.get_active())

    def save_later(self, section, value_fn, delay=DEBOUNCE_MS):
        """Save one settings section once the user stops changing it."""
        if self.updating:
            return
        self.update_settings_sensitivity()
        if section in self.pending:
            GLib.source_remove(self.pending[section])

        def go():
            self.pending.pop(section, None)
            self.run_helper(["settings", json.dumps({section: value_fn()})], "save the setting")
            return False
        self.pending[section] = GLib.timeout_add(delay, go)

    # ============================================================ shared

    def confirm(self, heading, body, action_label, on_yes, destructive=False):
        dialog = Adw.AlertDialog(heading=heading, body=body)
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("yes", action_label)
        dialog.set_response_appearance("yes", Adw.ResponseAppearance.DESTRUCTIVE if destructive
                                       else Adw.ResponseAppearance.SUGGESTED)
        dialog.connect("response", lambda _d, r: r == "yes" and on_yes())
        dialog.present(self)

    def refresh(self):
        if self.in_tray:
            return True             # hidden in the top bar: don't spend power
        self.state = nc.load_state()
        self.stats = nc.load_stats()
        m = nc.config_mtime()
        if m != self.cfg_mtime:
            self.cfg_mtime = m
            self.cfg = nc.load_config()
            if not self.pending:
                self.load_settings_widgets()
        cpu_t, gpu_t, sys_t = nc.temps()
        self.refresh_modes()
        if self.modes_page is not None:
            self.glance_cpu.set_label(fmt_temp(cpu_t))
            self.glance_gpu.set_label(fmt_temp(gpu_t))
            self.glance_fans.set_label(" · ".join(f"{r} RPM" for r in nc.fan_rpms() if r is not None) or "–")
            ac = nc.on_ac()
            self.glance_power.set_label("–" if ac is None else ("Plugged in" if ac else "On battery"))
        self.refresh_fans(cpu_t, gpu_t)
        self.refresh_monitor(cpu_t, gpu_t, sys_t)
        self.refresh_battery()
        self.refresh_automation()
        self.refresh_system()
        return True

    def run_async(self, cmd, on_done):
        """Run a program without freezing the window; on_done gets its output (or None)."""
        try:
            proc = Gio.Subprocess.new(cmd, Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_SILENCE)
        except GLib.Error:
            on_done(None)
            return

        def done(p, res):
            try:
                _, out, _ = p.communicate_utf8_finish(res)
            except GLib.Error:
                out = None
            on_done(out if p.get_exit_status() == 0 else None)
        proc.communicate_utf8_async(None, None, done)

    def run_helper(self, args, what, on_ok=None, program=None):
        program = program or HELPER
        cmd = [program, *args] if os.environ.get("NITRO_NO_PKEXEC") else ["pkexec", program, *args]
        try:
            proc = Gio.Subprocess.new(cmd, Gio.SubprocessFlags.STDERR_PIPE | Gio.SubprocessFlags.STDOUT_SILENCE)
        except GLib.Error as e:
            self.fail(what, e.message)
            return

        def done(p, res):
            try:
                _, _, err = p.communicate_utf8_finish(res)
            except GLib.Error as e:
                self.fail(what, e.message)
                return
            code = p.get_exit_status()
            err = (err or "").strip()
            if code == 10:
                self.toasts.add_toast(Adw.Toast(title=err, timeout=6))
                self.refresh()
            elif code == 126:
                self.toasts.add_toast(Adw.Toast(title=f"Didn't {what}: the password prompt was cancelled", timeout=5))
            elif code != 0:
                self.fail(what, err.splitlines()[-1] if err else "permission denied")
            else:
                if on_ok:
                    on_ok()
                self.cache.clear()          # something changed: read the hardware once more
                self.cfg_mtime = None
                self.refresh()
        proc.communicate_utf8_async(None, None, done)

    def run_admin(self, cmd, what, on_ok=None):
        self.toasts.add_toast(Adw.Toast(title=f"Enter your password to {what}. This can take a minute.", timeout=5))
        self.run_helper([cmd], what, program=ADMIN, on_ok=lambda: (
            self.toasts.add_toast(Adw.Toast(title=f"Done: {what}", timeout=5)), on_ok and on_ok()))

    def fail(self, what, reason):
        self.toasts.add_toast(Adw.Toast(title=f"Couldn't {what}: {reason}", timeout=6))
        self.cfg_mtime = None      # reload settings so the screen matches what's saved
        self.refresh()


class NitroApp(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.DEFAULT_FLAGS)
        self.accent_provider = None
        # "quit" can be triggered from outside over D-Bus: the top-bar icon's
        # "Quit Nitro Control" uses it to close the window properly.
        quit_action = Gio.SimpleAction.new("quit", None)
        quit_action.connect("activate", lambda *_: self.quit())
        self.add_action(quit_action)

    def apply_look(self, ui):
        sm = Adw.StyleManager.get_default()
        sm.set_color_scheme({"light": Adw.ColorScheme.FORCE_LIGHT, "dark": Adw.ColorScheme.FORCE_DARK}
                            .get(ui["theme"], Adw.ColorScheme.DEFAULT))
        display = Gdk.Display.get_default()
        if self.accent_provider:
            Gtk.StyleContext.remove_provider_for_display(display, self.accent_provider)
            self.accent_provider = None
        color = nc.ACCENTS.get(ui["accent"])
        if color:
            self.accent_provider = Gtk.CssProvider()
            self.accent_provider.load_from_data(
                f"@define-color accent_bg_color {color}; @define-color accent_color {color}; "
                "@define-color accent_fg_color white;".encode())
            Gtk.StyleContext.add_provider_for_display(display, self.accent_provider,
                                                      Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1)

    def do_activate(self):
        win = self.props.active_window
        if not win:
            provider = Gtk.CssProvider()
            provider.load_from_data(CSS.encode())
            Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), provider,
                                                      Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
            self.apply_look(nc.load_ui())
            win = NitroWindow(self)
            start_tray()
        win.set_visible(True)
        if win.in_tray:
            win.in_tray = False
            win.refresh()
        win.present()

    def do_shutdown(self):
        win = self.props.active_window
        if win and win.cooling.running:
            win.cooling.stop()
        Adw.Application.do_shutdown(self)


def start_tray():
    """Start the top-bar icon if it isn't running (it normally starts at login)."""
    tray = os.path.join(LIB, "tray.py")
    if ROOT or not os.path.exists(tray) or program_running("nitro-control/tray.py"):
        return
    subprocess.Popen([tray], start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


if __name__ == "__main__":
    sys.exit(NitroApp().run(sys.argv))
