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
| Standard ports (80, 443, 53) through iptables nat | homedroidd listens on 80 and 53 itself and relays to the real server; private sources only (the C65's kernel has no NAT) |
| Charge current limit | same MediaTek controls (`constant_charge_current_max`, `chg1_current`), same decimal/hex detection and restore |
| Thermal guard | battery temperature from `/sys/class/power_supply/battery/temp`; pauses modules by stopping their units |
| Wi-Fi watchdog | `ip` + `ping` probe; restarts Wi-Fi with `nmcli`, else `iwctl`, else `ip link` |
| zram | `/sys/block/zram0` + `mkswap`/`swapon`, swappiness in `/proc/sys/vm` |
| Generated module logins on the card | the same masked notice and Connection button; `/api/modules/<id>/notice` and `/connection` read the files in the rootfs or appdata |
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
modules run as root in their chroot, image modules in rootful podman.

The C65's kernel has no nf_tables and no iptables nat table, so the app's redirects can't work
there. Instead homedroidd listens on the low ports itself and relays to the real server:

- **Port 80** (TCP, IPv4 and IPv6) goes to a web server on 8080 when one is running, otherwise to the
  dashboard, so `http://<phone-ip>/` opens Homedroid.
- **Port 53** (UDP and TCP) goes to AdGuard Home on 1053 while it's installed and on. It listens only
  on the phone's private addresses (192.168.x.x, 10.x, 172.16-31.x, IPv6 ULA), so systemd-resolved
  keeps 127.0.0.53:53 and nothing clashes. A new DHCP address is picked up within a minute.
- **Port 443** stays off: there is no HTTPS listener yet.

Only clients with private addresses are served; the phone's public IPv6 addresses never answer DNS.
AdGuard Home's own settings are not changed. One difference from the app: AdGuard Home sees DNS
queries that came through port 53 as coming from the phone itself, so its per-client statistics
show one client. Devices that use port 1053 directly still show up one by one.

Switch it on from the Root page's **Standard ports** card and tick the ports you want (53 starts
unticked); switching the card off closes the ports.

## What works in this version

- Dashboard login, Overview (battery, temperatures, RAM, storage, CPU and network rates from `/proc`), Modules.
- Installing, updating, removing, clearing, turning on and off every catalog module; Alpine and podman modules.
- Generated logins: the module card's Connection button shows them, as in the app (AdGuard Home, Syncthing,
  qBittorrent, aria2, Stalwart through the notice; Mosquitto, the media stack, filex, n8n and others through connection details).
- Service logs (from the journal) and restarts.
- Root page: standard ports, charge current limit, thermal guard, Wi-Fi watchdog and zram, with the app's own settings and checks.
- Layout preferences (`/api/ui/prefs`).
- Storage folders, start order, update checks and Update all.
- Files (home folders, `/srv/homedroid`, module folders, mounted drives), Wake on LAN, Backups (tar archives).
- Terminal & SSH: the web terminal opens a login shell as the phone's own user (the first account in `/home`,
  or set `"terminalUser": "name"` in `/var/lib/homedroid/config.json`), or `/bin/sh` in Alpine. The SSH keys list
  is that user's `~/.ssh/authorized_keys`; sessions come from sshd's journal. sshd's own settings are not touched.
- Port forwarding: TCP/UDP rules to devices on the LAN. Only clients on private networks (LAN, Tailscale) can use
  a rule, because the phone also has a public IPv6 address; the Firewall page can narrow that further.
- Settings, diagnostics, job progress, Firewall, DDNS, Battery guard (smart plug only), Network tools, Databases and
  Documents, scheduled reboot, CPU governor, Web hosting (Caddy), Cloudflare Tunnel, Domains and request logs, Direct Share.
- Deployments: web apps from Git or an uploaded .zip/.tar.gz, built and run in Alpine under `/srv/<name>`, with
  pipelines, a deploy token (`/hooks/deploy/<name>`) and GitHub webhooks (`/hooks/github/<name>`).
- Mail (Stalwart setup), the MCP server for AI assistants, and AI: cloud services, the OpenAI-compatible API on
  port 8090 (home and tailnet clients only) and models on the phone through llama.cpp, built once inside Alpine.
- Minecraft (Paper versions and plugins), the desktop link and macro pads.
- Cluster: pair this phone with other Homedroid phones, Android or Linux, by address (port 8801, mutual TLS, the same
  pairing code on both screens). Manage another phone from this dashboard, copy files between phones, and move a
  module with its data (or a deployment) to another phone. Needs `sudo pacman -S python-pyopenssl`.
- USB drives (Root page, Disks): mounted at `/media/homedroid/<uuid>`, for module libraries, Files and Backups.
- Tailscale settings: login, device name, auth key, Headscale, exit node, subnet routes, tags, Serve and Funnel.
  Saving changes only those settings (`tailscale set`); nothing you set by hand on the phone is reset.
- Keeping the phone awake while the server runs, like the app's wake lock: a systemd-logind sleep inhibitor and the
  file `/run/homedroid/keep-awake` for the phone's own sleep script to check. Set `"keepAwake": false` in
  `/var/lib/homedroid/config.json` to let the phone sleep.

The rest of the app is listed with its plan in [MIGRATION.md](MIGRATION.md); menus not ported yet are hidden.

## Tests

```sh
cd linux && python -m unittest discover -s tests -t .
```

They check unit generation for every module in `apps.json`, the root feature logic, the device
readers against a fake `/sys`, that the pinned Alpine release matches `AlpineBranchCore.kt`, and the
API end to end on a temporary state folder. They don't start real units: that needs the phone.

## The C65 as measured (Dec 23)

- Xiaomi POCO C65 (`gust`), MT6768/MT6769V Helio G85, 6x A55 + 2x A75, Mali-G52 on panfrost.
- Mainline kernel 7.4-rc7 (own build), Arch Linux ARM, systemd 262, Python 3.14, podman 6.2 with crun, cgroup v2.
- Battery `/sys/class/power_supply/mt6358-battery` (`temp` in tenths of a degree); the charger is
  `bq25890-charger-0`, whose own `temp` is not the battery. `device.py` reads the battery.
- CPU temperatures in `a55-cluster-thermal`, `a75-cluster-thermal`, `cci-thermal`, `soc-thermal`.
- `wlan0` with NetworkManager, DHCP IPv4 plus public IPv6 addresses; systemd-resolved on 127.0.0.53:53.
- The kernel lacks overlayfs (podman needs `fuse-overlayfs`), nf_tables, the iptables nat table and
  REDIRECT, PSI, and a V4L2 H.264/HEVC encoder (`/dev/video0` is the JPEG encoder).
- Charging is held by the phone's own `charge-guard.service`, and zram by `zram-generator`: leave the
  Root page's charge current and zram cards off on this phone.
