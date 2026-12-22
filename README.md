# *THIS APP WAS MADE WITH SOME USE OF AI, FOR MY PERSONAL USE AND IM MAKING IT PUBLIC. ILL ONLY UPDATE IT IF I NEED TO*



# Nitro Control

A NitroSense-style control app for Acer Nitro laptops on Linux (GTK4 +
libadwaita). It was built and tested on an **Acer Nitro ANV15-52** (BIOS V1.60)
running Zorin OS 18 (GNOME on X11). Other Nitro and Predator models that use the
`acer_wmi` driver may work too, but are untested.

> Not affiliated with or endorsed by Acer. "Nitro" and "NitroSense" are Acer's
> trademarks and are used here only to describe what the app is for.

## Features

- **Modes:** Eco, Quiet, Balanced, Performance (Turbo only where the firmware
  allows it). Includes presets that combine a mode, fans, power limits and the
  screen refresh rate.
- **Fans:**
  - Auto, Max, Custom and Curve, with separate CPU and GPU curves.
  - An emergency switch to Max at 95 °C.
  - A 45-second fan cleaning run.
- **Battery:**
  - 80% charge limit and calibration.
  - Health, cycle count and battery temperature.
  - Estimated battery time for each mode, and a health history graph.
  - Charge alerts, and low-battery actions (Eco, then sleep).
- **Monitor:**
  - temperature graph;
  - CPU and GPU usage, speed and power, with throttling detection;
  - which apps keep the NVIDIA GPU awake;
  - SSD temperature and health;
  - a 2-minute cooling test;
  - a dust reminder and usage stats.
- **Automation:**
  - Switches mode when plugged in or on battery, while a game runs, by app
    rules, with an external monitor, and on a schedule.
  - Battery saver: 60 Hz, no Turbo Boost, dimming, PCIe, USB and audio power
    saving.
  - Do Not Disturb while gaming.
  - Temperature, throttling and dust alerts.
- **System:**
  - Graphics mode (via `prime-select`) and CPU power limits (Intel RAPL).
  - Microphone and webcam switches, and the MangoHud overlay.
  - Theme and accent colour, and the mode to use at startup.
  - Settings backup, import and reset, plus Repair and Uninstall.
- **Top-bar icon:** quick menu for modes, presets, fans, auto-switch, the mic
  and the webcam, plus Quit (closes the window and the icon; the service keeps
  running).
- **Full performance when you want it:**
  - In Performance on the charger, the CPU is told to favour speed
    (`energy_performance_preference`), so it reaches full clocks sooner.
  - The installer turns on NVIDIA Dynamic Boost (`nvidia-powerd`), which lets
    the GPU use up to its full power (75 W instead of 60 W on the RTX 4060).
    It's turned off again if the laptop doesn't support it.
  - A mode the firmware refused once (usually Turbo) is tested again at each
    install.
- **Light on the system:** reading the mode or fan settings goes through the
  laptop's firmware and briefly freezes every CPU core (a dropped frame in
  games), so the service waits for the kernel's change signal instead of
  polling. A window hidden in the top bar closes after 2 minutes to free its
  memory.

## Install

```bash
git clone <this repository>
cd nitro-control
sudo ./install.sh                  # app, background service, performance modes
sudo ./install.sh --fan-control    # optional: tests fan control first, keeps it only if it works
sudo ./install.sh --battery        # optional: battery driver (80% limit, calibration), needs dkms + kernel headers
```

Other options: `--no-fan-control`, `--no-battery`, `--uninstall`.

After installing, open **Nitro Control** from the app menu, or run `nitro-control`.

## How it works

| File | What it does |
|---|---|
| `app.py` | The window (GTK4/libadwaita) |
| `tray.py` | Top-bar icon (GTK3 + Ayatana AppIndicator), refresh rate, Do Not Disturb, notifications |
| `daemon.py` | Background service (`nitro-control.service`): auto-switch, fan curves, battery saver, power limits, stats |
| `helper.py` | Root helper run through polkit **without a password** (the policy allows it only for the person at the laptop). Accepts only a fixed set of commands with checked arguments |
| `admin.py` | Root helper that **always asks for your password**: repair, uninstall, installing optional packages |
| `nitrocore.py` | Shared hardware and settings code |
| `install.sh` | Installer |
| `battery-driver/` | Bundled copy of [frederik-h/acer-wmi-battery](https://github.com/frederik-h/acer-wmi-battery) |

The installer adds these driver options:

- `options acer_wmi predator_v4=1`, for performance modes and sensors;
- with `--fan-control`, also `force_caps=7206`, for fan control.

Settings are stored in `/etc/nitro-control/config.json`, and the look of the
app in `~/.config/nitro-control/ui.json`.

### Testing without the hardware

Every part can run against a fake `/sys` tree. Set `NITRO_TEST_ROOT=/path/to/fake`
and `NITRO_NO_PKEXEC=1`, and point `NITRO_HELPER` / `NITRO_ADMIN` at the files in
this folder. The test root is ignored whenever a helper runs through pkexec.


