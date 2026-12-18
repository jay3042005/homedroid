# Root features

Extra features for phones rooted with Magisk, KernelSU or APatch. Everything is **off by default**.
Homedroid never roots a phone, never ships an `su` binary, and never runs `su` until you turn on
**Root features** (phone: Settings → Root; dashboard: System → Root). Turning it on makes your root
manager ask whether Homedroid may use root.

Each feature has its own switch. Turning a feature off undoes what it changed; turning the master
switch off undoes every feature first. Root features can only be changed on the phone itself or from
its own dashboard, never by another phone in a cluster, and the read-only viewer login can't see them.

| Feature | What it does | Undone by switching off |
| --- | --- | --- |
| Keep modules alive | Lifts Android 12+'s phantom process limit, adds Homedroid to the battery-optimization allowlist, allows background running and puts the app in the active standby bucket. The dashboard also shows the equivalent `adb` commands for phones without root. | Restores the recorded previous values |
| Standard ports | Redirects ports 80 (web) and 53 (DNS, when AdGuard Home is installed) from the local network to Homedroid's own unprivileged ports with iptables. Never applied to loopback, Tailscale, the Wi-Fi repeater or tethering interfaces. Port 443 needs an HTTPS listener Homedroid doesn't have yet. | Removes its own `HD_PORTS` chains |
| Repeater without a proxy | While the Wi-Fi repeater runs, routes its clients through the phone (forwarding, NAT, policy routing, DNS), so they don't need the proxy settings. Keeps the repeater's "home network" rule. | Removes its chains and routing rules |
| USB disks | Scans USB mass storage (never internal storage) and mounts ext4, f2fs, vfat, exFAT and NTFS partitions inside Homedroid's storage, where they appear as storage volumes for modules. | Syncs and unmounts the disks it mounted |
| CPU power profile | Sets a CPU governor the phone offers. | Restores the previous governors |
| Charge current limit | Caps the current the charger puts into the battery (100 to 6000 mA), so a phone that stays plugged in charges gently and runs cooler. The control file is picked by what exists on the phone, not by its model name: `power_supply/*/constant_charge_current_max`, or MediaTek's `chg1_current` on Helio G85 phones such as the POCO C65 and Redmi 13C. It detects whether the control takes decimal or hexadecimal microamps, checks the value read back, and restores the previous value if the phone rejects it. Because charger and thermal drivers can change it, the limit is read back every 5 minutes and set again. | Restores the value it found before the first change |
| Thermal guard | Reads Android's battery temperature every 30 seconds and, at or above the pause temperature (45 °C by default), stops the modules you picked. They start again once the battery is down to the resume temperature (40 °C). Their data and settings are untouched. Runs only while the server runs. | Starts the paused modules again |
| Wi-Fi watchdog | Every minute checks that Wi-Fi has an address, a router and that the router (or an address you choose) answers ping or ARP. After 3 failed checks in a row (2 to 10) it switches Wi-Fi off and on again. Restarts back off from 5 minutes up to an hour while the network stays down, and Wi-Fi that you switched off is left alone. A restart also drops the phone's hotspot or repeater for a few seconds. Runs only while the server runs. | Stops checking (it changes no setting) |
| Compressed RAM swap (zram) | Sets the size and compression algorithm of Android's zram swap (`/dev/block/zram0`) and `vm.swappiness`. Each is optional; the algorithm list comes from the kernel. Resizing switches the swap off first, which moves its contents back to RAM, so it is refused when that wouldn't fit. A swap file on flash is left out on purpose, to spare the flash of a phone that runs all day. | Restores the size, algorithm and swappiness it found |
| Install updates as root | Homedroid's own updates (the Update button and the daily automatic update) are installed with `pm install -r` as root, so Android never asks for a tap on the phone, whoever installed the app first. Homedroid is named as the installer, so Android's own installer stops asking too. The update is checked exactly as without the feature: same package, newer version, same signing key, and SHA256SUMS for automatic updates. If `pm` refuses the update, Android's installer is used as before. | Nothing (it changes no setting) |
| Scheduled reboot | Restarts the phone at a set time and days, only after a minimum uptime (never a reboot loop). Turn on **Start on boot** so the server comes back. | Stops the schedule |
| Run modules with chroot (experimental) | Runs module daemons in a real chroot instead of proot: faster, but **modules then run as real root on the phone**. Modules that need System V IPC, container-image modules, the terminal, installs and deployments stay on proot. A daemon whose chroot launch keeps failing falls back to proot. | Modules restart under proot |

Battery guard also gains a **Root** control: instead of switching a smart plug, it stops and resumes
charging through the kernel's charging control (Samsung `batt_slate_mode`, Qualcomm
`input_suspend`/`charging_enabled`, MediaTek `current_cmd` and others). The control is picked by which
file exists, never by the model name, so a ROM that reports another model (for example a One UI port
on a POCO C65 that calls itself an S22 Ultra) still gets the phone's real control; on MediaTek Helio
G85 phones that is `battery/input_suspend`. Some of those kernels report an error even though they
took the value, so a write counts as done when the file reads back the value it was given. Charging is resumed whenever
the guard, root features or the server stop normally, and the guard writes "charge" first whenever it
starts. If Android kills Homedroid outright while charging is held (force stop, crash) and it isn't
started again, charging stays off until Homedroid starts or the phone reboots.

## Notes

- Root commands run one at a time in one `su` session, so the root manager asks once.
- Features are re-applied when the server starts and whenever its services are reconciled.
- On phones whose root manager runs `su` in a separate mount namespace, disks are mounted inside
  Homedroid's namespace with `nsenter`.
- Chroot mode trades isolation for speed. While it is on, root runs programs from Homedroid's Alpine
  files, and anything that runs as Homedroid (any module, including ones still on proot, a deployment,
  or the SSH user) can change those files. So with chroot mode on, **any compromised module or
  deployment can take over the whole phone**. Leave it off unless you trust everything you run and
  need the performance.
- Charge current limit, thermal guard and Battery guard all work on charging: they don't conflict,
  but a low current limit makes Battery guard take longer to reach its upper level.
- Thermal guard holds modules stopped the same way an update does, so a module paused for heat is
  not started again by an update or a reconcile until the battery has cooled down.
