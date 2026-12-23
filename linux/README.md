# Homedroid for Linux (Arch Linux ARM on the Poco C65)

A first version of Homedroid for a phone that boots Linux instead of Android. It keeps what makes
Homedroid Homedroid, the web dashboard, the module catalog and the C65 root features, and swaps the
Android plumbing underneath for the native Linux equivalents.

The Android app in `app/` is untouched (apart from the dashboard showing the OS name when the
server sends one) and stays the reference: this version reads the app's own `dashboard.html`,
`apps.json`, `resources.json`, `media-stack.sh` and helper scripts, so catalog changes reach both.

## What maps to what

| In the Android app | On Linux |
| --- | --- |
| Kotlin `ServerService`, `Dashboard`, `Http` | `homedroidd`, a Python 3 daemon (standard library only), run by `homedroid.service` |
| `dashboard.html` on port 8800 | the same file, same port, same login cookie and same-origin checks |
| Alpine rootfs entered through proot | the same pinned Alpine minirootfs, entered with a real chroot by systemd (`RootDirectory=`, `BindPaths=`) |
| `Supervisor` (restart with back-off, logs) | one generated systemd unit per module process, `Restart=on-failure` with growing delay, logs in the journal |
| `Oci` image puller + proot for image modules | `podman pull` + `podman run --network=host` in the unit |
| `{{secret}}`, `@data`, `@storage`, `@helpers` binds | resolved the same way, under `/var/lib/homedroid`; env files are root-only (0600) |
| FFmpeg shim to Android MediaCodec | a shim that uses a real V4L2 encoder when the kernel has one, software x264/x265 otherwise |
| Root features through `su` | direct writes to `/sys` and `/proc` (homedroidd is root) |
| Standard ports (80, 443, 53) | the same `HD_PORTS` nat chain, through `iptables` (nft) or `iptables-legacy`; private sources only |
| Charge current limit | same MediaTek controls (`constant_charge_current_max`, `chg1_current`), same decimal/hex detection and restore |
| Thermal guard | battery temperature from `/sys/class/power_supply/battery/temp`; pauses modules by stopping their units |
| Wi-Fi watchdog | `ip` + `ping` probe; restarts Wi-Fi with `nmcli`, else `iwctl`, else `ip link` |
| zram | `/sys/block/zram0` + `mkswap`/`swapon`, swappiness in `/proc/sys/vm` |
| SSH, Tailscale built-ins | the distribution's `sshd.service` and `tailscaled.service`, switched from the dashboard |

## Install on the phone

```sh
pacman -S --needed base-devel git
git clone -b arch-linux-c65 https://github.com/jay3042005/homedroid && cd homedroid/linux
makepkg -si                      # or: sudo sh install.sh
sudo systemctl enable --now homedroid
sudo cat /var/lib/homedroid/password
```

Then open `http://<phone-ip>:8800`. Optional: `podman` for image-based modules (Immich, n8n,
Audiobookshelf, Seerr and others), `networkmanager` or `iwd` for the Wi-Fi watchdog, `openssh` and
`tailscale` for those built-ins.

## Root access and ports 80 and 53

homedroidd runs as full root (no `User=`, no capability limits), and so does every module: Alpine
modules run as root in their chroot, image modules in rootful podman. Nothing stops a module from
binding a low port itself.

Ports 80 and 53 still come from the Root page's **Standard ports** card, as on Android, because that
keeps three things right: AdGuard Home keeps the DNS port 1053 that existing installs already have,
systemd-resolved's own stub on 127.0.0.53:53 never clashes with it, and only devices with private
addresses (10/8, 172.16/12, 192.168/16, 169.254/16, fc00::/7, fe80::/10) are redirected, so the
phone never answers DNS for the internet.

- **Port 80** goes to a web server on 8080 when one is running, otherwise to the dashboard, so
  `http://<phone-ip>/` opens Homedroid. On by default once the card is switched on.
- **Port 53** (UDP and TCP) goes to AdGuard Home on 1053 while it's installed and on. Off by default.
- **Port 443** stays off: there is no HTTPS listener yet.

Turn the card on and tick the ports you want; turn it off to remove every rule. The mapping follows
AdGuard Home and the 8080 web server within a minute, and is set again after a restart. It needs
`iptables` (`pacman -S iptables-nft`). If you run your own firewall with a strict INPUT policy, allow
8800 and 1053 from your network, since the redirected packets arrive on those ports.

## What works in this version

- Dashboard login, Overview (battery, temperatures, RAM, storage, CPU and network rates from `/proc`), Modules.
- Installing, updating, removing, clearing, turning on and off every catalog module; Alpine and podman modules.
- Service logs (from the journal) and restarts.
- Root page: standard ports, charge current limit, thermal guard, Wi-Fi watchdog and zram, with the app's own settings and checks.
- Layout preferences (`/api/ui/prefs`).

Not ported yet, and answered with a clear "not available on the Linux version" error: AI, IPCam,
IR, Wake on LAN, battery guard smart plug, deployments, files, terminal, mail, domains, DDNS,
firewall, backups, cluster, MCP, update checks. Those are the next candidates, roughly in that order of effort.

## Tests

```sh
cd linux && python -m unittest discover -s tests -t .
```

They check unit generation for every module in `apps.json`, the root feature logic, the device
readers against a fake `/sys`, that the pinned Alpine release matches `AlpineBranchCore.kt`, and the
API end to end on a temporary state folder. They don't start real units: that needs the phone.

## Assumptions about the C65's Arch install (please confirm)

- aarch64 userland on a kernel with the MediaTek downstream power supply driver, so the battery is
  `/sys/class/power_supply/battery` with `capacity`, `status` and `temp` (tenths of a degree), and a
  charge control at one of the paths above.
- CPU temperature in a thermal zone named like `mtktscpu`.
- Wi-Fi is `wlan0`, managed by NetworkManager or iwd.
- The kernel has zram, namespaces and cgroups enough for systemd's `RootDirectory=` and for podman.
- Arch Linux ARM's systemd is new enough for `RestartSteps=` (254 or later).
