#!/usr/bin/python3 -I
"""Nitro Control root helper, run through pkexec (allowed without a password
for the person at the laptop). It only accepts these commands:

  profile <low-power|quiet|balanced|balanced-performance|performance>
  fan <cpu|gpu|both> <auto|max>
  fan <cpu|gpu|both> custom <20-100>
  fan curve
  fan clean                      run both fans at Max for 45 seconds
  battery limit <on|off>
  battery calibrate <start|stop>
  preset <name>                  apply one of your presets
  preset off                     back to what you had before
  gaming <on|off>                same as: preset Gaming / preset off
  camera <on|off>
  gpu <nvidia|on-demand|intel>
  settings '<json object>'       change settings (see nitrocore.USER_SECTIONS)
  reset                          all settings back to defaults
"""

import json
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import nitrocore as nc  # noqa: E402

FAN_CHANNELS = {"cpu": [1], "gpu": [2], "both": [1, 2]}
BATTERY = nc.ROOT + "/sys/bus/wmi/drivers/acer-wmi-battery"
FALLBACK = 10          # exit code: done, but with a note for the user


class UsageError(Exception):
    pass


def note(msg):
    print(msg, file=sys.stderr)
    return FALLBACK


def cmd_profile(args):
    if len(args) != 1 or args[0] not in nc.PROFILES:
        raise UsageError("profile needs one of: " + ", ".join(nc.PROFILES))
    got = nc.set_profile(args[0])
    if got != args[0]:
        return note(f"Your laptop doesn't support {nc.PROFILE_NAMES[args[0]]}, "
                    f"so {nc.PROFILE_NAMES[got]} was used instead.")


def cmd_fan(args):
    cfg = nc.load_config()
    if args in (["curve"], ["clean"]) and not nc.fan_control_available():
        raise RuntimeError("fan control is not turned on")
    if args == ["curve"]:
        cfg["fan_mode"] = "curve"
        nc.save_config(cfg)          # the service takes it from here
        return
    if args == ["clean"]:
        os.makedirs(nc.RUN_DIR, exist_ok=True)
        nc.write(nc.CLEAN_UNTIL, int(time.time()) + nc.FAN_CLEAN_SECONDS)
        if not nc.ROOT:
            nc.set_fans([1, 2], "max")   # start now; the service ends it
        return
    if len(args) < 2 or args[0] not in FAN_CHANNELS:
        raise UsageError("fan needs: cpu|gpu|both auto|max|custom N, curve, or clean")
    which, mode = args[0], args[1]
    if mode in ("auto", "max") and len(args) == 2:
        nc.set_fans(FAN_CHANNELS[which], mode)
        cfg["fan_mode"] = mode
    elif mode == "custom" and len(args) == 3 and args[2].isdigit():
        pct = int(args[2])
        if not nc.FAN_MIN_PCT <= pct <= 100:
            raise UsageError(f"speed must be {nc.FAN_MIN_PCT}-100")
        nc.set_fans(FAN_CHANNELS[which], "custom", pct)
        for k in (["cpu", "gpu"] if which == "both" else [which]):
            cfg["fan_custom"][k] = pct
        cfg["fan_mode"] = "custom"
    else:
        raise UsageError("fan needs: cpu|gpu|both auto|max|custom N, curve, or clean")
    nc.save_config(cfg)


def cmd_battery(args):
    if not os.path.exists(BATTERY + "/health_mode"):
        raise RuntimeError("battery settings are not turned on")
    table = {("limit", "on"): ("health_mode", 1), ("limit", "off"): ("health_mode", 0),
             ("calibrate", "start"): ("calibration_mode", 1),
             ("calibrate", "stop"): ("calibration_mode", 0)}
    if tuple(args) not in table:
        raise UsageError("battery needs: limit on|off, or calibrate start|stop")
    f, v = table[tuple(args)]
    # -1 means this laptop doesn't have the setting; writing would never finish.
    if nc.read(f"{BATTERY}/{f}") == "-1":
        raise RuntimeError("this laptop doesn't offer that setting")
    nc.write(f"{BATTERY}/{f}", v)


def cmd_preset(args):
    if len(args) != 1:
        raise UsageError("preset needs a preset name, or off")
    cfg = nc.load_config()
    st = cfg["preset"]
    if args[0] == "off":
        if not st["active"]:
            return
        prev_profile, prev_fan = st["prev_profile"], st["prev_fan_mode"] or "auto"
        cfg["preset"] = dict(nc.DEFAULTS["preset"])
        cfg["fan_mode"] = prev_fan
        nc.save_config(cfg)
        if prev_profile:
            nc.set_profile(prev_profile)
        nc.apply_fan_mode(cfg, prev_fan)        # "curve": the service picks it up again
        return
    p = nc.find_preset(cfg, args[0])
    if not p:
        raise UsageError(f"there's no preset called {args[0]!r}")
    if not st["active"]:
        st["prev_profile"] = nc.get_profile()
        st["prev_fan_mode"] = cfg["fan_mode"]
    st["active"] = p["name"]
    nc.save_config(cfg)
    got = nc.set_profile(p["mode"])
    nc.apply_fan_mode(cfg, p["fans"])
    if got != p["mode"]:
        return note(f"{p['name']} is on. Your laptop doesn't support "
                    f"{nc.PROFILE_NAMES[p['mode']]}, so it uses {nc.PROFILE_NAMES[got]}.")


def cmd_gaming(args):
    if args not in (["on"], ["off"]):
        raise UsageError("gaming needs: on|off")
    return cmd_preset(["Gaming" if args == ["on"] else "off"])


def cmd_camera(args):
    if args not in (["on"], ["off"]):
        raise UsageError("camera needs: on|off")
    cam = nc.find_camera()
    if not cam:
        raise RuntimeError("no webcam found")
    if args == ["off"]:
        os.makedirs(nc.RUN_DIR, exist_ok=True)
        nc.write(nc.CAMERA_SAVED, cam[len(nc.ROOT):])     # so it can be found again
    nc.write(cam + "/authorized", 1 if args == ["on"] else 0)


def cmd_gpu(args):
    if len(args) != 1 or args[0] not in nc.GPU_MODES:
        raise UsageError("gpu needs one of: " + ", ".join(nc.GPU_MODES))
    if nc.ROOT:   # test mode: just record it
        nc.write(nc.ROOT + "/prime-mode", args[0])
        return
    r = subprocess.run(["/usr/bin/prime-select", args[0]], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout).strip() or "prime-select failed")


def cmd_settings(args):
    if len(args) != 1:
        raise UsageError("settings needs one JSON object")
    try:
        changes = json.loads(args[0])
    except ValueError:
        raise UsageError("settings: not valid JSON")
    if not isinstance(changes, dict) or not changes:
        raise UsageError("settings needs a JSON object")
    cfg = nc.load_config()
    for k, v in changes.items():
        if k not in nc.USER_SECTIONS:
            raise UsageError(f"can't change {k!r} here")
        cfg[k] = nc.validate_section(k, v)
    if cfg["preset"]["active"] and not nc.active_preset(cfg):
        cfg["preset"] = dict(nc.DEFAULTS["preset"])     # the active preset was deleted
    nc.save_config(cfg)


def cmd_reset(args):
    if args:
        raise UsageError("reset takes no arguments")
    import copy
    cfg = copy.deepcopy(nc.DEFAULTS)
    nc.save_config(cfg)
    nc.apply_fan_mode(cfg, "auto")


COMMANDS = {"profile": cmd_profile, "fan": cmd_fan, "battery": cmd_battery,
            "preset": cmd_preset, "gaming": cmd_gaming, "camera": cmd_camera,
            "gpu": cmd_gpu, "settings": cmd_settings, "reset": cmd_reset}


def main(argv):
    if not argv or argv[0] not in COMMANDS:
        print(__doc__.strip(), file=sys.stderr)
        return 2
    try:
        rc = COMMANDS[argv[0]](argv[1:])
        return rc or 0
    except UsageError as e:
        print(e, file=sys.stderr)
        return 2
    except (ValueError, RuntimeError, OSError) as e:
        print(e, file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
