#!/usr/bin/python3 -I
"""Nitro Control background service (runs as root under systemd).

Every 2 seconds it:
  - picks the automatic performance mode: low battery > app/game > schedule >
    external monitor > plugged in / on battery. It only switches when that
    choice changes, so a mode you pick yourself stays until something changes.
  - runs the fans: fan cleaning > preset fans > your fan curve(s)
  - battery saver on battery: Turbo Boost off, dimmer screen, power saving for
    PCIe, USB and audio
  - keeps CPU power limits applied (yours, or the active preset's)
  - low battery: Eco mode, then sleep (if turned on)
  - collects stats: time per mode, battery health per day, power use per mode,
    fan speeds over time (dust check), CPU/GPU throttling, SSD health
  - writes /run/nitro-control/state.json for the app and the top-bar icon
"""

import collections
import datetime
import glob
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import nitrocore as nc  # noqa: E402

TICK = 2
HISTORY = 300                 # graph samples (10 minutes)
STATS_SAVE_EVERY = 60         # seconds
GPU_POLL_EVERY = 30
GPU_HOT_C = 80          # nvidia-smi only runs when the GPU is at least this hot
FAN_CHECK_EVERY = 60    # seconds between checks that a curve-controlled fan is still in custom mode
SSD_POLL_EVERY = 3600
TURBO_MARK = nc.RUN_DIR + "/turbo-off-by-saver"
SAVER_SAVE = nc.RUN_DIR + "/saver-saved.json"   # what deep saver / dimming changed
EPP_GLOB = nc.ROOT + "/sys/devices/system/cpu/cpu[0-9]*/cpufreq/energy_performance_preference"
EPP_SAVE = nc.RUN_DIR + "/epp-before"            # the CPU's own setting, put back later
TOP_MODES = ("balanced-performance", "performance")
DUST_TEMP_RANGE = (60, 70)    # compare fan speed at this CPU temperature over weeks
DUST_RISE = 0.15              # 15% faster at the same temperature = dusty


def log(msg):
    print(msg, flush=True)


def run(cmd, timeout=10):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.stdout if r.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


class Service:
    def __init__(self):
        self.last_tick = None
        self.auto_key = None             # (reason, mode) last applied automatically
        self.before_auto = None          # mode from before automatic rules kicked in
        self.auto_set = None             # mode auto-switch itself set last
        self.app = None                  # (label, mode, kind) of the running app
        self.curve_pct = {1: None, 2: None}
        self.curve_emergency = False
        self.cleaning = False
        self.turbo_off_by_us = os.path.exists(TURBO_MARK)
        self.saver_active = os.path.exists(SAVER_SAVE)
        self.rapl_active = False
        self.slept_at_low = False
        self.history = collections.deque(maxlen=HISTORY)
        self.errors = {}
        self.running = True
        self.stats = nc.load_stats()
        self.last_stats_save = time.time()
        self.throttle_count = nc.read_int(nc.THROTTLE_COUNT)
        self.cpu_throttle_until = 0
        self.gpu_throttle = None
        self.last_gpu_poll = 0
        self.ssd = None
        self.last_ssd_poll = 0
        self.last_preset = None
        # Firmware reads (mode, fan mode) briefly freeze the whole laptop, so
        # they are kept to a minimum: see nc.ProfileWatch.
        self.profile = nc.ProfileWatch()
        self.last_fan_check = 0
        self.wake = threading.Event()        # lets the service stop at once without polling

    def error(self, key, msg):
        if self.errors.get(key) != msg:
            log(f"{key}: {msg}")
        self.errors[key] = msg

    def clear(self, key):
        self.errors.pop(key, None)

    # ---------------------------------------------------------- modes

    def startup(self, cfg):
        if cfg["startup_mode"] != "last":
            try:
                got = nc.set_profile(cfg["startup_mode"])
                log(f"startup mode: {got}")
            except (OSError, RuntimeError) as e:
                self.error("startup", str(e))

    def auto_target(self, cfg, ac, bat):
        """(reason, mode) the automatic rules want right now, or None."""
        if nc.active_preset(cfg):
            return None
        lb = cfg["low_battery"]
        if lb["enabled"] and ac is False and bat and bat["capacity"] is not None \
                and bat["capacity"] <= lb["eco_at"]:
            return ("low battery", "low-power")
        a = cfg["auto_switch"]
        if a["enabled"]:
            self.app = nc.find_app(a)
            if self.app:
                return (f"{self.app[2]}: {self.app[0]}", self.app[1])
        else:
            self.app = None
        s = cfg["schedule"]
        if s["enabled"] and nc.in_time_window(s["start"], s["end"]):
            return ("schedule", s["mode"])
        if a["enabled"]:
            if a["monitor_enabled"] and ac is not False and nc.external_monitor_connected():
                return ("external monitor", a["monitor_mode"])
            return ("plugged in", a["ac_mode"]) if ac is not False else ("on battery", a["battery_mode"])
        return None

    TEMPORARY = ("low battery", "app:", "game:", "schedule")

    def modes(self, cfg, ac, bat):
        target = self.auto_target(cfg, ac, bat)
        current = self.profile.get()
        if self.auto_key and self.auto_set and current != self.auto_set:
            # You picked a mode yourself while a rule was active: that's the
            # one to come back to, not whatever was there before.
            self.before_auto, self.auto_set = current, current
        if target is None:
            # A temporary rule ended (low battery, an app, the schedule): go back
            # to the mode from before it. If auto-switch was just turned off,
            # leave the mode as it is.
            temporary = self.auto_key and self.auto_key[0].startswith(self.TEMPORARY)
            if temporary and self.before_auto and self.before_auto != current \
                    and not nc.active_preset(cfg):
                try:
                    self.profile.value = nc.set_profile(self.before_auto)
                    log(f"{self.auto_key[0]} over: back to {self.before_auto}")
                except (OSError, RuntimeError) as e:
                    self.error("auto-switch", str(e))
            self.auto_key, self.before_auto, self.auto_set = None, None, None
            return
        if target == self.auto_key:
            return
        if self.auto_key is None:
            self.before_auto = current
        try:
            got = nc.set_profile(target[1])
            self.profile.value = got
            log(f"{target[0]}: {got}")
            self.auto_key, self.auto_set = target, got
            self.clear("auto-switch")
        except (OSError, RuntimeError) as e:
            self.error("auto-switch", str(e))

    def low_battery_sleep(self, cfg, ac, bat):
        lb = cfg["low_battery"]
        if not (lb["enabled"] and lb["sleep_at"]) or not bat or bat["capacity"] is None:
            return
        if ac is not False or bat["capacity"] > lb["sleep_at"] + 2:
            self.slept_at_low = False
            return
        if bat["capacity"] <= lb["sleep_at"] and not self.slept_at_low and not nc.ROOT:
            self.slept_at_low = True
            log(f"battery at {bat['capacity']}%: going to sleep")
            subprocess.Popen(["systemctl", "suspend"])

    # ---------------------------------------------------------- fans

    def fans(self, cfg, cpu, gpu, resumed):
        if not nc.fan_control_available():
            return
        preset = nc.active_preset(cfg)
        cleaning = (nc.read_int(nc.CLEAN_UNTIL) or 0) > time.time()
        try:
            if cleaning:
                if not self.cleaning or resumed:
                    log("fan cleaning: Max")
                    nc.set_fans([1, 2], "max")
                self.cleaning = True
                return
            if self.cleaning:
                self.cleaning = False
                log("fan cleaning done")
                try:
                    os.unlink(nc.CLEAN_UNTIL)
                except OSError:
                    pass
                self.curve_pct = {1: None, 2: None}
                mode = preset["fans"] if preset else cfg["fan_mode"]
                nc.apply_fan_mode(cfg, mode)
                if mode != "curve":
                    return
            mode = preset["fans"] if preset else cfg["fan_mode"]
            if resumed and mode != "curve":
                # The firmware can reset the fans while the laptop sleeps.
                nc.apply_fan_mode(cfg, mode)
            if mode != "curve":
                self.curve_pct, self.curve_emergency = {1: None, 2: None}, False
                return
            self.run_curve(cfg, cpu, gpu, resumed)
            self.clear("fans")
        except (OSError, RuntimeError) as e:
            self.error("fans", str(e))

    def run_curve(self, cfg, cpu, gpu, resumed=False):
        known = [t for t in (cpu, gpu) if t is not None]
        if not known:
            return
        hottest = max(known) / 1000
        if hottest >= nc.FAN_EMERGENCY_C:
            if not self.curve_emergency:
                log(f"{hottest:.0f} C: fans to Max")
                nc.set_fans([1, 2], "max")
                self.curve_emergency = True
            self.curve_pct = {1: 100, 2: 100}
            return
        if cfg["fan_curve_split"]:
            temps = {1: (cpu or gpu) / 1000, 2: (gpu or cpu) / 1000}
            curves = {1: cfg["fan_curve"], 2: cfg["fan_curve_gpu"]}
        else:
            temps = {1: hottest, 2: hottest}
            curves = {1: cfg["fan_curve"], 2: cfg["fan_curve"]}
        # Every fan read or write is a firmware call that briefly freezes the
        # laptop, so speeds move in 5% steps (no write for a 1% wobble) and the
        # fan mode is only re-checked once a minute or after sleep.
        check = resumed or time.time() - self.last_fan_check > FAN_CHECK_EVERY
        if check:
            self.last_fan_check = time.time()
        for ch in (1, 2):
            target = nc.curve_pct(curves[ch], temps[ch])
            target = max(nc.FAN_MIN_PCT, min(100, 5 * round(target / 5)))
            prev = self.curve_pct[ch]
            if prev is not None and target < prev:
                target = max(target, prev - 5)      # slow down gently
            # Rewrite if changed, after an emergency, or if something (sleep,
            # the firmware) took the fan out of custom mode.
            lost = check and prev is not None and nc.pwm_enable(ch) != "1"
            if target != prev or self.curve_emergency or lost:
                nc.set_fans([ch], "custom", target, known_custom=prev is not None and not lost
                            and not self.curve_emergency)
            self.curve_pct[ch] = target
        self.curve_emergency = False

    # ---------------------------------------------------------- battery saver

    def battery_saver(self, cfg, ac):
        s = cfg["battery_saver"]
        on = s["enabled"] and ac is False and not nc.active_preset(cfg)
        self.turbo(on and s["no_turbo"])
        self.saver_extras(on, s)

    def turbo(self, want_off):
        if not os.path.exists(nc.NO_TURBO):
            return
        try:
            if want_off and nc.read(nc.NO_TURBO) != "1":
                nc.write(nc.NO_TURBO, 1)
                self.turbo_off_by_us = True
                os.makedirs(nc.RUN_DIR, exist_ok=True)
                open(TURBO_MARK, "w").close()
                log("on battery: Turbo Boost off")
            elif not want_off and self.turbo_off_by_us:
                nc.write(nc.NO_TURBO, 0)
                self.turbo_off_by_us = False
                if os.path.exists(TURBO_MARK):
                    os.unlink(TURBO_MARK)
                log("Turbo Boost back on")
            self.clear("turbo")
        except OSError as e:
            self.error("turbo", str(e))

    def saver_targets(self, s):
        """{sysfs file: value on battery} for dimming and deep power saving."""
        t = {}
        if s["dim"]:
            for b in glob.glob(nc.ROOT + "/sys/class/backlight/*"):
                cur, mx = nc.read_int(b + "/brightness"), nc.read_int(b + "/max_brightness")
                if cur and mx:
                    t[b + "/brightness"] = max(1, round(cur * (100 - s["dim_pct"]) / 100))
                break
        if s["deep"]:
            aspm = nc.ROOT + "/sys/module/pcie_aspm/parameters/policy"
            if os.path.exists(aspm):
                t[aspm] = "powersave"
            hda = nc.ROOT + "/sys/module/snd_hda_intel/parameters/power_save"
            if os.path.exists(hda):
                t[hda] = "1"
            for dev in glob.glob(nc.ROOT + "/sys/bus/usb/devices/*"):
                ctl = dev + "/power/control"
                if ":" in os.path.basename(dev) or not os.path.exists(ctl):
                    continue
                # Leave keyboards, mice and game controllers alone (they lag when suspended).
                classes = {nc.read(i + "/bInterfaceClass") for i in glob.glob(dev + "/*:*")}
                if "03" in classes or nc.read(dev + "/bDeviceClass") == "09":
                    continue
                t[ctl] = "auto"
        return t

    def saver_extras(self, on, s):
        try:
            if on and not self.saver_active:
                saved = {}
                for f, v in self.saver_targets(s).items():
                    old = nc.read(f)
                    if old is None:
                        continue
                    if "pcie_aspm" in f:
                        old = old.split("[")[1].split("]")[0] if "[" in old else old
                    try:
                        nc.write(f, v)
                        saved[f] = [old, str(v)]
                    except OSError:
                        pass          # some settings can't change on some laptops
                nc.atomic_write_json(SAVER_SAVE, saved, 0o600)
                self.saver_active = True
                log(f"battery saver: {len(saved)} power settings changed")
            elif not on and self.saver_active:
                saved = nc.load_json(SAVER_SAVE, {}) or {}
                for f, (old, ours) in saved.items():
                    # Brightness: only restore if you haven't changed it since.
                    if f.endswith("/brightness") and nc.read(f) != ours:
                        continue
                    try:
                        nc.write(f, old)
                    except OSError:
                        pass
                try:
                    os.unlink(SAVER_SAVE)
                except OSError:
                    pass
                self.saver_active = False
                log("battery saver: settings restored")
            self.clear("battery-saver")
        except OSError as e:
            self.error("battery-saver", str(e))

    # ---------------------------------------------------------- power limits

    def power_limits(self, cfg):
        zones = nc.rapl_zones()
        if not zones:
            return
        preset = nc.active_preset(cfg)
        p = cfg["power_limits"]
        want = preset["pl"] if preset and preset["pl"] else ([p["pl1"], p["pl2"]] if p["enabled"] else None)
        try:
            if want:
                if not os.path.exists(nc.RAPL_SAVE):
                    saved = {z: [nc.read_int(z + "/constraint_0_power_limit_uw"),
                                 nc.read_int(z + "/constraint_1_power_limit_uw")] for z in zones}
                    nc.atomic_write_json(nc.RAPL_SAVE, saved, 0o600)
                for z in zones:
                    # Performance modes reset these, so keep putting them back.
                    for c, watts in ((0, want[0]), (1, want[1])):
                        f = f"{z}/constraint_{c}_power_limit_uw"
                        if nc.read_int(f) != watts * 1000000:
                            nc.write(f, watts * 1000000)
                if self.rapl_active != tuple(want):
                    log(f"power limits: {want[0]} W sustained, {want[1]} W boost")
                self.rapl_active = tuple(want)
            elif os.path.exists(nc.RAPL_SAVE):
                saved = nc.load_json(nc.RAPL_SAVE, {}) or {}
                for z, (a, b) in saved.items():
                    if a:
                        nc.write(z + "/constraint_0_power_limit_uw", a)
                    if b:
                        nc.write(z + "/constraint_1_power_limit_uw", b)
                os.unlink(nc.RAPL_SAVE)
                mode = self.profile.get()
                if mode:
                    nc.set_profile(mode)        # let the firmware set its own limits again
                self.rapl_active = False
                log("power limits back to default")
            self.clear("power-limits")
        except (OSError, RuntimeError, ValueError) as e:
            self.error("power-limits", str(e))

    def cpu_response(self, ac, force_off=False):
        """In Performance (or Turbo) on the charger, tell the CPU to favour speed
        over saving power (energy_performance_preference "performance"): it then
        reaches full clocks sooner, which keeps game frame times steadier. The
        desktop's power profile normally keeps it at "balance_performance".
        Put back as it was in every other case."""
        files = sorted(glob.glob(EPP_GLOB))
        if not files:
            return
        want = not force_off and ac is not False and self.profile.value in TOP_MODES
        try:
            if want:
                cur = nc.read(files[0])
                if cur != "performance":
                    if not os.path.exists(EPP_SAVE) and cur:
                        os.makedirs(nc.RUN_DIR, exist_ok=True)
                        nc.write(EPP_SAVE, cur)
                    for f in files:
                        nc.write(f, "performance")
                    log("CPU set to respond at full speed (Performance on the charger)")
            elif os.path.exists(EPP_SAVE):
                old = nc.read(EPP_SAVE) or "balance_performance"
                for f in files:
                    if nc.read(f) == "performance":
                        nc.write(f, old)
                os.unlink(EPP_SAVE)
                log(f"CPU response back to {old}")
            self.clear("cpu-response")
        except OSError as e:
            self.error("cpu-response", str(e))

    # ---------------------------------------------------------- monitoring

    def throttling(self, gpu_temp=None):
        now = time.time()
        c = nc.read_int(nc.THROTTLE_COUNT)
        if c is not None and self.throttle_count is not None and c > self.throttle_count:
            self.cpu_throttle_until = now + 10
            day = self.stats.setdefault("throttle", {})
            key = datetime.date.today().isoformat()
            day[key] = day.get(key, 0) + (c - self.throttle_count)
        self.throttle_count = c
        if gpu_temp is not None and gpu_temp < GPU_HOT_C * 1000:
            self.gpu_throttle = None        # only real heat is reported, so a cool GPU needs no nvidia-smi call
        elif now - self.last_gpu_poll >= GPU_POLL_EVERY and not nc.ROOT:
            self.last_gpu_poll = now
            self.gpu_throttle = self.gpu_throttle_reason()

    def gpu_throttle_reason(self):
        awake = None
        for d in glob.glob("/sys/bus/pci/devices/*"):
            if nc.read(d + "/vendor") == "0x10de" and (nc.read(d + "/class") or "").startswith("0x03"):
                awake = nc.read(d + "/power/runtime_status") != "suspended"
        if not awake or not shutil.which("nvidia-smi"):
            return None
        q = "--query-gpu={},utilization.gpu,temperature.gpu"
        out = run(["nvidia-smi", q.format("clocks_event_reasons.active"), "--format=csv,noheader,nounits"]) or \
            run(["nvidia-smi", q.format("clocks_throttle_reasons.active"), "--format=csv,noheader,nounits"])
        try:
            parts = [x.strip() for x in (out or "").split("\n")[0].split(",")]
            mask, temp = int(parts[0], 16), float(parts[2])
        except (ValueError, IndexError):
            return None
        # Only real heat counts. Laptop drivers report a "software heat
        # slowdown" even when idle and cool (the maker's own GPU tuning), and
        # hitting the power limit in games is normal, so neither is a warning.
        if mask & 0x40:
            return "heat (hardware protection)"
        if mask & (0x20 | 0x08) and temp >= 83:
            return "heat"
        return None

    def ssd_health(self):
        now = time.time()
        if now - self.last_ssd_poll < SSD_POLL_EVERY or nc.ROOT or not shutil.which("nvme"):
            return
        self.last_ssd_poll = now
        drives = []
        for dev in sorted(glob.glob("/dev/nvme[0-9]")):
            out = run(["nvme", "smart-log", dev, "-o", "json"])
            try:
                j = json.loads(out)
            except (TypeError, ValueError):
                continue
            drives.append({"dev": os.path.basename(dev),
                           "used_pct": j.get("percent_used", j.get("percentage_used")),
                           "spare_pct": j.get("avail_spare"),
                           "written_tb": round(j.get("data_units_written", 0) * 512000 / 1e12, 1),
                           "warning": j.get("critical_warning", 0)})
        self.ssd = drives

    def collect_stats(self, cfg, ac, bat, cpu, gpu, dt):
        st = self.stats
        today = datetime.date.today().isoformat()
        days = st.setdefault("days", {})
        d = days.setdefault(today, {"ac": 0, "bat": 0, "modes": {}, "cpu_sum": 0, "gpu_sum": 0, "n": 0})
        d["ac" if ac is not False else "bat"] += dt
        mode = self.profile.value
        if mode:
            d["modes"][mode] = d["modes"].get(mode, 0) + dt
        if cpu is not None and gpu is not None:
            d["cpu_sum"] += cpu / 1000
            d["gpu_sum"] += gpu / 1000
            d["n"] += 1
        for old in sorted(days)[:-60]:
            del days[old]

        if bat and bat["health"] is not None:
            st.setdefault("battery_health", {})[today] = bat["health"]

        # Power use per mode on battery (smoothed), for "battery time per mode".
        if ac is False and bat and bat["watts"] and mode:
            pw = st.setdefault("power_by_mode", {})
            prev = pw.get(mode)
            pw[mode] = round(bat["watts"] if prev is None else prev * 0.98 + bat["watts"] * 0.02, 2)

        # Dust check: CPU fan speed at a fixed temperature, in Auto fan mode only.
        rpm = nc.fan_rpms()[0]
        if rpm and cpu and cfg["fan_mode"] == "auto" and not nc.active_preset(cfg) \
                and DUST_TEMP_RANGE[0] <= cpu / 1000 < DUST_TEMP_RANGE[1]:
            y, w, _ = datetime.date.today().isocalendar()
            wk = st.setdefault("dust", {}).setdefault(f"{y}-W{w:02d}", {"sum": 0, "n": 0})
            wk["sum"] += rpm
            wk["n"] += 1

        if time.time() - self.last_stats_save >= STATS_SAVE_EVERY:
            self.save_stats()

    def save_stats(self):
        try:
            nc.atomic_write_json(nc.STATS, self.stats)
            self.last_stats_save = time.time()
        except OSError as e:
            self.error("stats", str(e))

    def dust_warning(self):
        weeks = [(k, v) for k, v in sorted(self.stats.get("dust", {}).items()) if v["n"] >= 30]
        if len(weeks) < 3:
            return None
        first = weeks[0][1]["sum"] / weeks[0][1]["n"]
        last = weeks[-1][1]["sum"] / weeks[-1][1]["n"]
        rise = (last - first) / first if first else 0
        return round(rise * 100) if rise >= DUST_RISE else None

    # ---------------------------------------------------------- main loop

    def tick(self):
        now = time.time()
        dt = 0 if self.last_tick is None else now - self.last_tick
        resumed = self.last_tick is not None and dt > TICK * 4      # woke from sleep
        if resumed:
            log("woke from sleep: re-applying fans and power limits")
            dt = TICK
        self.last_tick = now

        cfg = nc.load_config()
        ac = nc.on_ac()
        bat = nc.battery_info()
        cpu, gpu, system = nc.temps()
        self.history.append([round(now), cpu, gpu])

        preset = cfg["preset"]["active"]
        if preset != self.last_preset:
            self.auto_key, self.auto_set = None, None   # re-evaluate automatic modes after a preset ends
            self.last_preset = preset

        self.modes(cfg, ac, bat)
        self.low_battery_sleep(cfg, ac, bat)
        self.fans(cfg, cpu, gpu, resumed)
        self.battery_saver(cfg, ac)
        self.power_limits(cfg)
        self.cpu_response(ac)
        self.throttling(gpu)
        self.ssd_health()
        self.collect_stats(cfg, ac, bat, cpu, gpu, dt)

        pl1, pl2 = nc.rapl_limits()
        state = {
            "time": now,
            "ac": ac,
            "profile": self.profile.value,
            "auto_reason": self.auto_key[0] if self.auto_key else None,
            "app": list(self.app) if self.app else None,
            "game": self.app[0] if self.app and self.app[2] == "game" else None,
            "fan_curve_pct": self.curve_pct[1],
            "fan_curve_pct_gpu": self.curve_pct[2],
            "fan_cleaning": self.cleaning,
            "turbo_off_by_saver": self.turbo_off_by_us,
            "saver_active": self.saver_active,
            "power_limits_now": [pl1, pl2],
            "cpu_throttling": now < self.cpu_throttle_until,
            "gpu_throttling": self.gpu_throttle,
            "dust_rise_pct": self.dust_warning(),
            "ssd": self.ssd,
            "external_monitor": nc.external_monitor_connected(),
            "history": list(self.history),
            "errors": self.errors,
        }
        try:
            nc.atomic_write_json(nc.STATE, state)
        except OSError as e:
            log(f"can't write state: {e}")

    def shutdown(self, *_):
        self.running = False
        self.wake.set()

    def cleanup(self):
        cfg = nc.load_config()
        try:
            if any(v is not None for v in self.curve_pct.values()) or self.cleaning:
                nc.set_fans([1, 2], "auto")     # never leave fans stuck at a fixed speed
            self.turbo(False)
            self.cpu_response(None, force_off=True)
            self.saver_extras(False, cfg["battery_saver"])
        except (OSError, RuntimeError):
            pass
        self.save_stats()
        try:
            os.unlink(nc.STATE)
        except OSError:
            pass

    def run(self, once=False):
        signal.signal(signal.SIGTERM, self.shutdown)
        signal.signal(signal.SIGINT, self.shutdown)
        log("Nitro Control service started")
        self.startup(nc.load_config())
        while self.running:
            try:
                self.tick()
            except Exception as e:  # keep the service alive no matter what
                log(f"unexpected error: {e!r}")
            if once:
                break
            self.wake.wait(TICK)                 # sleeps the whole tick; a stop signal ends it early
        if not once:
            self.cleanup()
        log("Nitro Control service stopped")


if __name__ == "__main__":
    Service().run(once="--once" in sys.argv)
