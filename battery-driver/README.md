# acer-wmi-battery (bundled)

Unmodified copy of the open-source Acer battery driver by Frederik Harwath:
https://github.com/frederik-h/acer-wmi-battery (commit 9f90d75, GPL-2.0-or-later, see LICENSE).

It gives Linux the two battery settings from Acer's Windows software:
the 80% charge limit ("health mode") and battery calibration.
`install.sh --battery` installs it with DKMS so it is rebuilt after kernel updates.
