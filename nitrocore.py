"""Shared code for Nitro Control: hardware access through /sys, the settings
file (/etc/nitro-control/config.json), the service's state file
(/run/nitro-control/state.json) and its long-term stats
(/var/lib/nitro-control/stats.json)."""

import copy
import datetime
import glob
import json
import os
import re
import select
import tempfile
import time

# Test hook: run everything against a fake /sys, /proc, /etc, /run, /var tree.
# Never honoured when started through pkexec (the root helpers).
ROOT = "" if os.environ.get("PKEXEC_UID") else (
    os.environ.get("NITRO_TEST_ROOT") or os.environ.get("NITRO_SYSFS_ROOT", ""))
CONFIG = ROOT + "/etc/nitro-control/config.json"
STATE = ROOT + "/run/nitro-control/state.json"
RUN_DIR = ROOT + "/run/nitro-control"
CLEAN_UNTIL = RUN_DIR + "/fan-clean-until"
VAR_DIR = ROOT + "/var/lib/nitro-control"
RAPL_SAVE = VAR_DIR + "/rapl-defaults.json"
STATS = VAR_DIR + "/stats.json"
# Modes the driver lists but this laptop's firmware refuses (learned on first try).
REFUSED = VAR_DIR + "/refused-modes.json"
NO_TURBO = ROOT + "/sys/devices/system/cpu/intel_pstate/no_turbo"
RAPL_ZONES = ["/sys/class/powercap/intel-rapl:0", "/sys/class/powercap/intel-rapl-mmio:0"]
THROTTLE_COUNT = ROOT + "/sys/devices/system/cpu/cpu0/thermal_throttle/package_throttle_count"

PROFILES = ["low-power", "quiet", "balanced", "balanced-performance", "performance"]
PROFILE_NAMES = {"low-power": "Eco", "quiet": "Quiet", "balanced": "Balanced",
                 "balanced-performance": "Performance", "performance": "Turbo"}
FAN_MODES = ["auto", "max", "custom", "curve"]
FAN_MODE_NAMES = {"auto": "Auto", "max": "Max", "custom": "Custom", "curve": "Curve"}
REFRESH_CHOICES = ["none", "max", "low"]
REFRESH_NAMES = {"none": "Don't change", "max": "Highest", "low": "60 Hz"}
FAN_MIN_PCT = 20
FAN_EMERGENCY_C = 95      # curve mode jumps to Max at this temperature
FAN_CLEAN_SECONDS = 45
GPU_MODES = ["nvidia", "on-demand", "intel"]

DEFAULT_CURVE = [[50, 25], [65, 40], [75, 60], [85, 100]]
DEFAULT_PRESETS = [
    {"name": "Gaming", "mode": "performance", "fans": "max", "refresh": "max", "pl": None},
    {"name": "Lap mode", "mode": "quiet", "fans": "auto", "refresh": "none", "pl": [25, 45]},
    {"name": "Movie night", "mode": "quiet", "fans": "auto", "refresh": "none", "pl": None},
    {"name": "Study", "mode": "balanced", "fans": "curve", "refresh": "none", "pl": None},
]

DEFAULTS = {
    "auto_switch": {"enabled": False, "ac_mode": "balanced-performance",
                    "battery_mode": "quiet", "games_enabled": True,
                    "game_mode": "performance", "games": [],
                    "app_rules": [],
                    "monitor_enabled": False, "monitor_mode": "balanced-performance"},
    "schedule": {"enabled": False, "start": "23:00", "end": "08:00", "mode": "quiet"},
    "low_battery": {"enabled": False, "eco_at": 10, "sleep_at": 5},
    "startup_mode": "last",
    "fan_mode": "auto",
    "fan_custom": {"cpu": 50, "gpu": 50},
    "fan_curve": DEFAULT_CURVE,
    "fan_curve_gpu": DEFAULT_CURVE,
    "fan_curve_split": False,
    "battery_saver": {"enabled": False, "low_refresh": True, "no_turbo": True,
                      "dim": True, "dim_pct": 30, "deep": True},
    "alerts": {"enabled": True, "threshold": 90, "throttle": True, "dust": True},
    "charge_alerts": {"enabled": False, "full": True, "low": True, "low_at": 20},
    "dnd_gaming": False,
    "power_limits": {"enabled": False, "pl1": 45, "pl2": 95},
    "presets": DEFAULT_PRESETS,
    "preset": {"active": None, "prev_profile": None, "prev_fan_mode": None},
}
# Sections the app may change with "helper settings"; fan_mode and preset are
# managed by dedicated helper commands.
USER_SECTIONS = ["auto_switch", "schedule", "low_battery", "startup_mode", "fan_custom",
                 "fan_curve", "fan_curve_gpu", "fan_curve_split", "battery_saver", "alerts",
                 "charge_alerts", "dnd_gaming", "power_limits", "presets"]
APP_NAME_RE = re.compile(r"^[A-Za-z0-9._+ -]{1,64}$")
PRESET_NAME_RE = re.compile(r"^[A-Za-z0-9 ._'&+-]{1,32}$")
TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


# ---------------------------------------------------------------- validation

def _bool(v):
    if not isinstance(v, bool):
        raise ValueError("expected true/false")
    return v


def _int(v, lo, hi):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != int(v):
        raise ValueError("expected a whole number")
    v = int(v)
    if not lo <= v <= hi:
        raise ValueError(f"must be between {lo} and {hi}")
    return v


def _profile(v):
    if v not in PROFILES:
        raise ValueError(f"unknown mode {v!r}")
    return v


def _merge(name, value):
    return dict(DEFAULTS[name], **(value if isinstance(value, dict) else {}))


def _curve(value):
    if not isinstance(value, list) or not 2 <= len(value) <= 6:
        raise ValueError("a fan curve needs 2 to 6 points")
    pts = []
    for p in value:
        if not isinstance(p, list) or len(p) != 2:
            raise ValueError("each point is [temperature, speed]")
        pts.append([_int(p[0], 30, 94), _int(p[1], FAN_MIN_PCT, 100)])
    for a, b in zip(pts, pts[1:]):
        if b[0] <= a[0]:
            raise ValueError("temperatures must go up from point to point")
        if b[1] < a[1]:
            raise ValueError("speeds can't go down as temperature goes up")
    return pts


def _app_name(v):
    if not isinstance(v, str) or not APP_NAME_RE.match(v.strip()):
        raise ValueError(f"invalid program name {v!r}")
    return v.strip()


def _power_limits_pair(v):
    if not isinstance(v, list) or len(v) != 2:
        raise ValueError("power limits are [sustained, boost]")
    a, b = _int(v[0], 10, 80), _int(v[1], 15, 140)
    if b < a:
        raise ValueError("boost power can't be lower than sustained power")
    return [a, b]


def validate_section(name, value):
    """Return a cleaned copy of one settings section or raise ValueError."""
    if name == "auto_switch":
        d = _merge(name, value)
        games = d["games"]
        if not isinstance(games, list) or len(games) > 50:
            raise ValueError("games must be a list of up to 50 names")
        rules = d["app_rules"]
        if not isinstance(rules, list) or len(rules) > 50:
            raise ValueError("app rules must be a list of up to 50 entries")
        clean_rules = []
        for r in rules:
            if not isinstance(r, dict):
                raise ValueError("each app rule is {app, mode}")
            clean_rules.append({"app": _app_name(r.get("app")), "mode": _profile(r.get("mode"))})
        return {"enabled": _bool(d["enabled"]), "ac_mode": _profile(d["ac_mode"]),
                "battery_mode": _profile(d["battery_mode"]),
                "games_enabled": _bool(d["games_enabled"]),
                "game_mode": _profile(d["game_mode"]), "games": [_app_name(g) for g in games],
                "app_rules": clean_rules,
                "monitor_enabled": _bool(d["monitor_enabled"]),
                "monitor_mode": _profile(d["monitor_mode"])}
    if name == "schedule":
        d = _merge(name, value)
        for k in ("start", "end"):
            if not isinstance(d[k], str) or not TIME_RE.match(d[k]):
                raise ValueError("times look like 23:00")
        if d["start"] == d["end"]:
            raise ValueError("start and end can't be the same time")
        return {"enabled": _bool(d["enabled"]), "start": d["start"], "end": d["end"],
                "mode": _profile(d["mode"])}
    if name == "low_battery":
        d = _merge(name, value)
        out = {"enabled": _bool(d["enabled"]), "eco_at": _int(d["eco_at"], 5, 50),
               "sleep_at": _int(d["sleep_at"], 0, 20)}
        if out["sleep_at"] and out["sleep_at"] >= out["eco_at"]:
            raise ValueError("sleep must happen at a lower charge than Eco")
        return out
    if name == "startup_mode":
        if value != "last" and value not in PROFILES:
            raise ValueError("startup mode is 'last' or a mode")
        return value
    if name == "fan_mode":
        if value not in FAN_MODES:
            raise ValueError("unknown fan mode")
        return value
    if name == "fan_custom":
        d = _merge(name, value)
        return {k: _int(d[k], FAN_MIN_PCT, 100) for k in ("cpu", "gpu")}
    if name in ("fan_curve", "fan_curve_gpu"):
        return _curve(value)
    if name in ("fan_curve_split", "dnd_gaming"):
        return _bool(value)
    if name == "battery_saver":
        d = _merge(name, value)
        out = {k: _bool(d[k]) for k in ("enabled", "low_refresh", "no_turbo", "dim", "deep")}
        out["dim_pct"] = _int(d["dim_pct"], 10, 60)
        return out
    if name == "alerts":
        d = _merge(name, value)
        return {"enabled": _bool(d["enabled"]), "threshold": _int(d["threshold"], 70, 100),
                "throttle": _bool(d["throttle"]), "dust": _bool(d["dust"])}
    if name == "charge_alerts":
        d = _merge(name, value)
        return {"enabled": _bool(d["enabled"]), "full": _bool(d["full"]), "low": _bool(d["low"]),
                "low_at": _int(d["low_at"], 5, 50)}
    if name == "power_limits":
        d = _merge(name, value)
        pl = _power_limits_pair([d["pl1"], d["pl2"]])
        return {"enabled": _bool(d["enabled"]), "pl1": pl[0], "pl2": pl[1]}
    if name == "presets":
        if not isinstance(value, list) or len(value) > 12:
            raise ValueError("up to 12 presets")
        out, names = [], set()
        for p in value:
            if not isinstance(p, dict):
                raise ValueError("each preset is an object")
            n = p.get("name")
            if not isinstance(n, str) or not PRESET_NAME_RE.match(n.strip()):
                raise ValueError(f"invalid preset name {n!r}")
            n = n.strip()
            if n.lower() in names:
                raise ValueError(f"two presets are called {n!r}")
            names.add(n.lower())
            if p.get("fans") not in FAN_MODES:
                raise ValueError("preset fans must be auto, max, custom or curve")
            if p.get("refresh") not in REFRESH_CHOICES:
                raise ValueError("preset refresh must be none, max or low")
            out.append({"name": n, "mode": _profile(p.get("mode")), "fans": p["fans"],
                        "refresh": p["refresh"],
                        "pl": None if p.get("pl") is None else _power_limits_pair(p["pl"])})
        return out
    if name == "preset":
        d = _merge(name, value)
        return {"active": d["active"] if isinstance(d["active"], str) else None,
                "prev_profile": d["prev_profile"] if d["prev_profile"] in PROFILES else None,
                "prev_fan_mode": d["prev_fan_mode"] if d["prev_fan_mode"] in FAN_MODES else None}
    raise ValueError(f"unknown setting {name!r}")


def load_config():
    """Settings merged with defaults; a broken section falls back to defaults."""
    try:
        with open(CONFIG) as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            raw = {}
    except (OSError, ValueError):
        raw = {}
    # Settings from the previous version: the single gaming preset.
    old = raw.get("gaming")
    if isinstance(old, dict) and "preset" not in raw:
        raw["preset"] = {"active": "Gaming" if old.get("active") else None,
                         "prev_profile": old.get("prev_profile"),
                         "prev_fan_mode": old.get("prev_fan_mode")}
    cfg = copy.deepcopy(DEFAULTS)
    for k in DEFAULTS:
        if k in raw:
            try:
                cfg[k] = validate_section(k, raw[k])
            except ValueError:
                pass
    if cfg["preset"]["active"] and not find_preset(cfg, cfg["preset"]["active"]):
        cfg["preset"]["active"] = None
    return cfg


def find_preset(cfg, name):
    for p in cfg["presets"]:
        if name and p["name"].lower() == name.lower():
            return p
    return None


def active_preset(cfg):
    return find_preset(cfg, cfg["preset"]["active"])


def atomic_write_json(path, data, mode=0o644):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp-")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def save_config(cfg):
    atomic_write_json(CONFIG, cfg)


def config_mtime():
    try:
        return os.stat(CONFIG).st_mtime
    except OSError:
        return 0


def load_json(path, default=None):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def load_state():
    """The service's latest state, or None if it isn't running."""
    st = load_json(STATE)
    if not isinstance(st, dict) or time.time() - st.get("time", 0) > 10:
        return None
    return st


def load_stats():
    st = load_json(STATS, {})
    return st if isinstance(st, dict) else {}


def in_time_window(start, end, now=None):
    """True if the local time is between start and end ("HH:MM"), across midnight too."""
    now = now or datetime.datetime.now()
    cur = now.hour * 60 + now.minute
    s = int(start[:2]) * 60 + int(start[3:])
    e = int(end[:2]) * 60 + int(end[3:])
    return s <= cur < e if s < e else (cur >= s or cur < e)


# ---------------------------------------------------------------- sysfs

def read(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return None


def read_int(path):
    try:
        return int(read(path))
    except (TypeError, ValueError):
        return None


def write(path, value):
    with open(path, "w") as f:
        f.write(str(value))


def find_profile_dir():
    for d in sorted(glob.glob(ROOT + "/sys/class/platform-profile/*")):
        if "acer" in (read(d + "/name") or ""):
            return d
    return None


def refused_modes():
    v = load_json(REFUSED, [])
    return [m for m in v if m in PROFILES] if isinstance(v, list) else []


def profile_choices():
    """Modes this laptop really offers, in order from Eco to Turbo."""
    d = find_profile_dir()
    listed = (read(d + "/choices") or "").split() if d else []
    refused = refused_modes()
    return [m for m in PROFILES if m in listed and m not in refused]


def fallback_mode(mode):
    """The mode itself if available, else the closest available one below it."""
    choices = profile_choices()
    if mode in choices:
        return mode
    below = [m for m in PROFILES[:PROFILES.index(mode)] if m in choices] if mode in PROFILES else []
    return below[-1] if below else (choices[0] if choices else None)


def get_profile():
    """Reads the mode from the firmware. Each such read freezes the whole laptop
    for about 5 ms (enough to drop a frame in a game), so anything that runs
    all the time uses ProfileWatch or the service's state file instead."""
    d = find_profile_dir()
    return read(d + "/profile") if d else None


LEGACY_PROFILE = ROOT + "/sys/firmware/acpi/platform_profile"
PROFILE_RECHECK = 60       # seconds; a safety net, normally the kernel tells us


class ProfileWatch:
    """The current mode without asking the firmware every few seconds. It reads
    once, then again only when the kernel signals a change (a mode picked here,
    with the NitroSense key, or by another app) or after PROFILE_RECHECK."""

    def __init__(self):
        self.value, self.when, self.f, self.poll = None, 0, None, None
        self.last_open = 0
        self.open()

    def open(self):
        self.last_open = time.time()
        if self.f:
            try:
                self.f.close()
            except OSError:
                pass
        self.f, self.poll = None, None
        try:
            if ROOT:
                raise OSError("test files can't signal changes")
            self.f = open(LEGACY_PROFILE)
            v = self.f.read().strip()
            if not v:
                raise OSError("empty")
            self.value, self.when = v, time.time()
            self.poll = select.poll()
            self.poll.register(self.f, select.POLLPRI | select.POLLERR)
        except OSError:
            if self.f:
                self.f.close()
            self.f, self.poll = None, None

    def get(self):
        now = time.time()
        if self.poll is None:
            # No change signal (test mode, an older kernel, or the Acer driver
            # is being reloaded): try to open the file again now and then, and
            # meanwhile read the mode directly, at most every 10 seconds on
            # real hardware (fake test files are cheap to read).
            if not ROOT and now - self.last_open > 10:
                self.open()
                if self.poll is not None:
                    return self.value
            if ROOT or self.value is None or now - self.when > 10:
                self.value, self.when = get_profile(), now
            return self.value
        try:
            if self.poll.poll(0) or now - self.when > PROFILE_RECHECK:
                self.f.seek(0)
                v = self.f.read().strip()       # this read re-arms the signal
                if not v:
                    raise OSError("empty")
                self.value, self.when = v, now
        except OSError:
            # Reloading the Acer driver replaces the file, and the old one then
            # signals a "change" forever and fails every read. Open the new one
            # instead of falling back to a slow firmware read every tick.
            self.open()
            if self.poll is None:
                self.value, self.when = get_profile(), now
        return self.value
        try:
            if self.poll.poll(0) or time.time() - self.when > PROFILE_RECHECK:
                self.f.seek(0)
                self.value = self.f.read().strip() or get_profile()   # this read re-arms the signal
                self.when = time.time()
        except OSError:
            self.value, self.when = get_profile(), time.time()
        return self.value


def set_profile(mode):
    """Switch mode. If the firmware refuses it, remember that and use the
    closest mode below instead. Returns the mode actually set."""
    d = find_profile_dir()
    if not d:
        raise RuntimeError("Acer performance modes not found")
    target = fallback_mode(mode)
    if target is None:
        raise RuntimeError(f"this laptop doesn't offer mode {mode}")
    try:
        write(d + "/profile", target)
        return target
    except OSError as e:
        if e.errno != 5 or (os.geteuid() != 0 and not ROOT):
            raise
    # EIO: the firmware doesn't support this mode.
    atomic_write_json(REFUSED, sorted(set(refused_modes()) | {target}))
    nxt = fallback_mode(target)
    if nxt is None or nxt == target:
        raise RuntimeError(f"your laptop doesn't support {PROFILE_NAMES.get(target, target)}")
    write(d + "/profile", nxt)
    return nxt


def find_hwmon(name):
    for h in sorted(glob.glob(ROOT + "/sys/class/hwmon/hwmon*")):
        if read(h + "/name") == name:
            return h
    return None


def find_hwmons(name):
    return [h for h in sorted(glob.glob(ROOT + "/sys/class/hwmon/hwmon*")) if read(h + "/name") == name]


def temps():
    """(cpu, gpu, system) in millidegrees; any may be None."""
    acer = find_hwmon("acer")
    cpu = read_int(acer + "/temp1_input") if acer else None
    if cpu is None:
        core = find_hwmon("coretemp")
        cpu = read_int(core + "/temp1_input") if core else None
    gpu = read_int(acer + "/temp2_input") if acer else None
    system = read_int(acer + "/temp3_input") if acer else None
    return cpu, gpu, system


def fan_rpms():
    acer = find_hwmon("acer")
    return [read_int(f"{acer}/fan{c}_input") if acer else None for c in (1, 2)]


def fan_control_available():
    acer = find_hwmon("acer")
    return bool(acer and os.path.exists(acer + "/pwm1_enable"))


def pwm_enable(channel):
    acer = find_hwmon("acer")
    return read(f"{acer}/pwm{channel}_enable") if acer else None


def set_fans(channels, mode, pct=None, known_custom=False):
    """channels: list of 1 (CPU) / 2 (GPU); mode: auto, max or custom."""
    acer = find_hwmon("acer")
    if not acer or not os.path.exists(acer + "/pwm1_enable"):
        raise RuntimeError("fan control is not turned on")
    for c in channels:
        if mode == "auto":
            write(f"{acer}/pwm{c}_enable", 2)
        elif mode == "max":
            write(f"{acer}/pwm{c}_enable", 0)
        elif mode == "custom":
            pct = max(FAN_MIN_PCT, min(100, int(pct)))
            # Reading pwm_enable is a firmware call too: skip it when the caller
            # already knows the fan is in custom mode.
            if not known_custom and read(f"{acer}/pwm{c}_enable") != "1":
                write(f"{acer}/pwm{c}_enable", 1)
            write(f"{acer}/pwm{c}", (pct * 255 + 50) // 100)
        else:
            raise ValueError(mode)


def apply_fan_mode(cfg, mode):
    """Put the fans in one of the saved fan modes (curve is run by the service)."""
    if not fan_control_available():
        return
    if mode == "custom":
        set_fans([1], "custom", cfg["fan_custom"]["cpu"])
        set_fans([2], "custom", cfg["fan_custom"]["gpu"])
    elif mode in ("auto", "max"):
        set_fans([1, 2], mode)


def curve_pct(curve, temp_c):
    """Fan speed for a temperature, interpolated along the curve."""
    if temp_c <= curve[0][0]:
        return curve[0][1]
    for (t1, p1), (t2, p2) in zip(curve, curve[1:]):
        if temp_c <= t2:
            return round(p1 + (p2 - p1) * (temp_c - t1) / (t2 - t1))
    return curve[-1][1]


def power_supplies():
    ac, bat = None, None
    for p in sorted(glob.glob(ROOT + "/sys/class/power_supply/*")):
        t = read(p + "/type")
        if t == "Mains" and ac is None:
            ac = p
        elif t == "Battery" and bat is None:
            bat = p
    return ac, bat


def on_ac():
    ac, _ = power_supplies()
    return None if ac is None else read(ac + "/online") == "1"


def battery_info():
    """Battery numbers, or None if there is no battery."""
    _, b = power_supplies()
    if not b:
        return None
    full = read_int(b + "/charge_full") or read_int(b + "/energy_full")
    design = read_int(b + "/charge_full_design") or read_int(b + "/energy_full_design")
    volts = read_int(b + "/voltage_now")
    p = read_int(b + "/power_now")
    if p is None:
        i = read_int(b + "/current_now")
        p = i * volts / 1e6 if i is not None and volts is not None else None
    energy = read_int(b + "/energy_now")             # µWh
    if energy is None:
        charge = read_int(b + "/charge_now")         # µAh
        energy = charge * volts / 1e6 if charge is not None and volts else None
    return {"capacity": read_int(b + "/capacity"), "status": read(b + "/status"),
            "health": round(full * 100 / design) if full and design else None,
            "cycles": read_int(b + "/cycle_count"),
            "watts": None if p is None else abs(p) / 1e6,
            "energy_wh": None if energy is None else energy / 1e6}


def external_monitor_connected():
    for c in glob.glob(ROOT + "/sys/class/drm/card*-*"):
        name = os.path.basename(c).split("-", 1)[1]
        if name.startswith(("eDP", "LVDS", "DSI")) or "Writeback" in name:
            continue
        if read(c + "/status") == "connected":
            return True
    return False


def rapl_zones():
    return [ROOT + z for z in RAPL_ZONES if os.path.exists(ROOT + z + "/constraint_0_power_limit_uw")]


def rapl_limits():
    """(PL1 W, PL2 W) as the processor currently sees them (lowest zone wins)."""
    pl1, pl2 = [], []
    for z in rapl_zones():
        a, b = read_int(z + "/constraint_0_power_limit_uw"), read_int(z + "/constraint_1_power_limit_uw")
        if a:
            pl1.append(a / 1e6)
        if b:
            pl2.append(b / 1e6)
    return (min(pl1) if pl1 else None, min(pl2) if pl2 else None)


CAMERA_SAVED = RUN_DIR + "/camera"
CAMERA_WORDS = ("camera", "webcam", "video", "facing", "uvc")


def find_camera():
    """USB device folder of the built-in webcam (a USB video-class device), or None.
    A webcam that's switched off hides its interfaces, so it's found again from
    the note helper.py leaves, or by its name."""
    for iface in sorted(glob.glob(ROOT + "/sys/bus/usb/devices/*:*")):
        if read(iface + "/bInterfaceClass") == "0e":
            return iface.rsplit(":", 1)[0]
    saved = read(CAMERA_SAVED)
    if saved and os.path.exists(ROOT + saved + "/authorized"):
        return ROOT + saved
    for dev in sorted(glob.glob(ROOT + "/sys/bus/usb/devices/*")):
        if ":" in os.path.basename(dev) or read(dev + "/authorized") != "0":
            continue
        if any(w in (read(dev + "/product") or "").lower() for w in CAMERA_WORDS):
            return dev
    return None


def camera_enabled():
    cam = find_camera()
    return None if not cam else read(cam + "/authorized") == "1"


def find_app(auto, game_names=True):
    """What's running that auto-switch cares about: (label, mode) or None.
    Steam games and named games use the games mode; app rules use their own."""
    games_on = auto["games_enabled"]
    games = {g.lower() for g in auto["games"]} if games_on else set()
    rules = {r["app"].lower(): r["mode"] for r in auto["app_rules"]}
    found_rule = None
    for d in glob.glob(ROOT + "/proc/[0-9]*"):
        try:
            with open(d + "/cmdline", "rb") as f:
                args = f.read().split(b"\0")
        except OSError:
            continue
        if games_on and b"SteamLaunch" in args:
            appid = next((a.decode(errors="replace") for a in args if a.startswith(b"AppId=")), None)
            return ("Steam game" + (f" ({appid})" if appid else ""), auto["game_mode"], "game")
        if not games and not rules:
            continue
        comm = (read(d + "/comm") or "").lower()
        exe = os.path.basename(args[0].decode(errors="replace")).lower() if args and args[0] else ""
        for n in (comm, exe):
            if n and n in games:
                return (n, auto["game_mode"], "game")
            if n and n in rules and not found_rule:
                found_rule = (n, rules[n], "app")
    return found_rule


# ---------------------------------------------------------------- your own app preferences
# Kept in your home folder (no password needed): look of the app and small
# reminders the top-bar icon keeps track of.

UI_DEFAULTS = {"theme": "system", "accent": "red", "close_to_tray": True, "dust_notified": 0}
ACCENTS = {"system": None, "red": "#c01c28", "blue": "#3584e4", "green": "#2ec27e",
           "purple": "#9141ac", "orange": "#e66100"}


def ui_path():
    if ROOT:
        return ROOT + "/home/nitro-control-ui.json"
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, "nitro-control", "ui.json")


def load_ui():
    d = load_json(ui_path(), {})
    out = dict(UI_DEFAULTS)
    if isinstance(d, dict):
        if d.get("theme") in ("system", "light", "dark"):
            out["theme"] = d["theme"]
        if d.get("accent") in ACCENTS:
            out["accent"] = d["accent"]
        if isinstance(d.get("close_to_tray"), bool):
            out["close_to_tray"] = d["close_to_tray"]
        if isinstance(d.get("dust_notified"), (int, float)):
            out["dust_notified"] = d["dust_notified"]
    return out


def save_ui(ui):
    atomic_write_json(ui_path(), ui, 0o600)
