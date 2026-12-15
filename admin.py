#!/usr/bin/python3 -I
"""Nitro Control admin helper, run through pkexec. Unlike helper.py this one
always asks for your password, because it installs or removes software.

  repair            reinstall Nitro Control from its saved copy
  uninstall         remove Nitro Control completely
  fan-control       (re)test and turn on fan control
  battery-driver    (re)install the battery settings driver
  install-mangohud  install the MangoHud in-game overlay (from Ubuntu)
  install-nvme      install nvme-cli, so SSD health can be read (from Ubuntu)
"""

import os
import subprocess
import sys

SRC = "/usr/local/share/nitro-control/src"
INSTALL = {"repair": [], "uninstall": ["--uninstall"], "fan-control": ["--fan-control"],
           "battery-driver": ["--battery"]}
PACKAGES = {"install-mangohud": "mangohud", "install-nvme": "nvme-cli"}


def main(argv):
    if len(argv) != 1 or argv[0] not in {**INSTALL, **PACKAGES}:
        print(__doc__.strip(), file=sys.stderr)
        return 2
    cmd = argv[0]
    if cmd in PACKAGES:
        r = subprocess.run(["apt-get", "install", "-y", PACKAGES[cmd]],
                           capture_output=True, text=True,
                           env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "DEBIAN_FRONTEND": "noninteractive"})
        if r.returncode != 0:
            lines = (r.stderr or r.stdout).strip().splitlines()
            print(lines[-1] if lines else "install failed", file=sys.stderr)
            return 3
        return 0
    script = os.path.join(SRC, "install.sh")
    if not os.path.isfile(script):
        print("the saved copy of Nitro Control is missing", file=sys.stderr)
        return 3
    r = subprocess.run(["/bin/bash", script, *INSTALL[cmd]], capture_output=True, text=True,
                       env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin"})
    out = (r.stdout + r.stderr).strip()
    print(out, file=sys.stderr)
    return 0 if r.returncode == 0 else 3


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
