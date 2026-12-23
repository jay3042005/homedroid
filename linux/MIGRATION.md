# Porting the Android app to Homedroid for Linux

Everything the Android app does, compared with `linux/`, with a verdict for each:

- **port**: rebuild it in homedroidd, keeping the dashboard's API so the page works unchanged.
- **Linux equivalent**: use what Arch Linux already has (a package or systemd), driven from the dashboard.
- **hide**: the phone can't do it on Linux; the dashboard hides it there.

Status: **done**, **next** (being worked on), or **later**. The dashboard hides every menu that isn't done
(`LINUX_TABS` in `dashboard.html`), so nothing half-ported fails in front of you. Built from the dashboard's own
API calls and the Kotlin sources, plus the measured notes in the handoff from the phone.

## Modules

| What | Android | Verdict | Status |
|---|---|---|---|
| Install, update, remove, clear data, on/off | ServerService, Supervisor, proot | port (systemd units, Alpine chroot, podman) | done |
| Generated logins on the card (Connection button) | NoticeCore, ModuleConnectionCore | port | done |
| Library folder per module | Config.storageDir, chosen in the phone app | port, with a Folder button on the card (Linux only) | done |
| Start order (`after`, Start order dialog) | StartOrderCore | port (each unit waits for the ports it starts after) | done |
| Container modules | own OCI puller + proot | Linux equivalent: podman (`fuse-overlayfs` on the C65) | done, untested on the phone |
| Jellyfin hardware encoding | ffmpeg shim to MediaCodec | port: real V4L2 encoder if there is one, else fast software x264 | done |
| Update check, Update all | AppUpdates | port (same five drivers; image versions recorded at pull) | done |
| Job progress bar | Jobs progress | port | done (apk and wget; podman pulls show no bar) |
| First-run login for Audiobookshelf (`setup-login`) | AppAuth | port | done |
| "Finish setup" notice (`dismiss-setup-notice`) | SetupNoticeCore | port | done |
| Minecraft server settings, versions, plugins | MinecraftCore, MinecraftPaper | port | done |
| Move a module to another phone (`export`, move) | Cluster | port with Cluster | done (the app's HDMOVE1 archive, so modules move between Android and Linux phones too; between two Linux phones file owners come along; removing a module now keeps its library unless you type "delete", as on Android) |

## Built-in modules

| What | Android | Verdict | Status |
|---|---|---|---|
| SSH & SFTP | own Go sshd | Linux equivalent: OpenSSH (`sshd.service`), keys only | done (switch) |
| Tailscale | bundled tailscaled | Linux equivalent: Arch's tailscale, `--netfilter-mode=off` on the C65 | done (switch, login, device name, auth key, login server, exit node, subnet routes, tags, Serve and Funnel for the dashboard and modules; settings change only what the dashboard sets, never with a reset; no local proxy, programs on the phone reach the tailnet directly) |
| Web hosting | bundled Caddy on 8080 | Linux equivalent: Arch's caddy, config written by homedroidd | done (pacman -S caddy; sites in /srv/homedroid/www) |
| Cloudflare Tunnel | bundled cloudflared | Linux equivalent: Arch's cloudflared | done (pacman -S cloudflared) |
| AI (chat, OpenAI-compatible API, routines, briefs) | llama.cpp for Android, cloud providers | port (CPU llama.cpp, providers as is) | done (llama.cpp built on the phone, CPU only; briefs are read aloud with espeak-ng) |
| Wake on LAN | magic packet | port | done |
| Battery guard (smart plug) | battery level + HTTP plug | port, smart plug only: charging stays with the phone's own charge-guard | done |
| Network tools (discovery, DNS, scans, speed test) | NetworkTools | port | done (discovery: TCP, SSDP and the neighbour table; no mDNS) |
| IPCam | Android camera, MediaCodec | hide: the C65's camera has no Linux driver path for this yet | hidden |
| IR blaster | Android ConsumerIrManager | hide for good: no IR support in Linux on this phone | hidden |
| Cloudflare solver | Android WebView | hide: needs a browser engine on the phone | hidden |

## Dashboard areas

| What | Android | Verdict | Status |
|---|---|---|---|
| Overview, status, metrics | Device, Metrics | port | done |
| Root page | RootFeatures | port, per feature below | done |
| Settings: dashboard password, start on boot, logs, DNS | Config | port (password, DNS); start on boot is systemd's | done |
| Diagnostics report | DiagnosticsCore | port | done |
| Viewer password (read-only login) | ViewerAccessCore | port | done (same rules: only read-only pages, secrets cut from the answers) |
| Files | FileBrowser | port | done |
| Backups | Backups | port | done |
| Terminal | sshd's terminal listener | port (a pty in homedroidd over the same WebSocket) | done |
| SSH keys, sessions, history | SshAdmin | port: the terminal user's ~/.ssh/authorized_keys, sshd's logins from the journal, bash history | done |
| Port forwarding | PortForwarder | port | done |
| Databases, Documents | Databases (SQLite) | port (Python's sqlite3) | done |
| Dynamic DNS | Ddns | port | done |
| Firewall (who may open the dashboard) | Firewall | port | done (web rules: Caddy, port 80 and port forwarding) |
| Domains, request logs | Domains + Caddy | port with Web hosting | done (needs Caddy 2.7 or newer, as Arch ships) |
| Deployments, pipelines, hooks | Deploys, DeployApi | port | done (Git or uploaded archive, built and run in Alpine; deploy token and GitHub webhook hooks; moving a deployment to another phone, rolling it out to every phone and load balancing across them (through web hosting's Caddy) work; static sites are served by busybox httpd in Alpine instead of Caddy) |
| Mail (Stalwart setup) | Mail | port | done (setup wizard, DNS records, checks, accounts, certificate; same ports as on Android) |
| Cluster | Cluster | port | done (the app's protocol: mutual TLS on 8801, the same 10-digit pairing code, so Linux and Android phones can join one cluster; manage another phone from this dashboard; copy and move files between phones; pairing requests only from the home network or the tailnet; no automatic discovery yet, pair by address; needs python-pyopenssl) |
| MCP | Mcp | port | done (Streamable HTTP and SSE, token, audit log; the dashboard agent needs the AI page) |
| Desktop & MacroPads | DesktopLink, MacroPads | port | done (deck in the dashboard, paired computers, HTTP buttons, images and fonts; the phone-screen deck and the phone camera as a webcam are Android-only) |
| Direct Share (`/share/`) | DirectShare | port | done |
| App update | Updater (APK) | Linux equivalent: `git pull` + `makepkg`; the page shows the version | done (version only) |
| Wi-Fi repeater | Android Wi-Fi Direct | hide: Android only | hidden |

## Root features

| What | Android | Verdict | Status |
|---|---|---|---|
| Standard ports 80, 443, 53 | iptables nat | port without NAT: homedroidd relays the ports itself | done |
| Thermal guard | battery temperature | port | done, untested on the phone |
| Wi-Fi watchdog | `cmd wifi` | port (nmcli, iwctl or ip link) | done, test with the owner present |
| Charge current limit | MediaTek sysfs | keep for other phones; on the C65 charging belongs to charge-guard | done; says "managed by the system" when there's no control |
| zram | /sys/block/zram0 | keep for other phones; leave zram-generator's zram alone | done; only shows zram when zram-generator owns it |
| Keep alive | Android doze, wake locks | Linux equivalent: a logind sleep inhibitor and a keep-awake file the phone's sleep script can check | done on Homedroid's side: "Stay awake while the server runs" on the Root page, off by default (it costs battery); while on, `/run/homedroid/keep-awake` exists and logind sleep is inhibited; the phone's own sleep script still has to check the file |
| Disks (USB drives) | mount through su | port | done (USB partitions only, mounted at /media/homedroid/<uuid>, shown in Files and Backups; ext4, f2fs, btrfs, xfs, vfat, exFAT and NTFS) |
| CPU governor | sysfs | port, opt-in, careful with the phone's smoothness | done (off until turned on in Root) |
| Reboot | `reboot` | port (systemctl reboot, asks first) | done (scheduled, off until turned on in Root) |
| Root updates (install APK updates as root) | pm install | hide: Android only | hidden |
| Wi-Fi repeater routing | Android routing | hide: Android only | hidden |
| Chroot mode | chroot instead of proot | not needed: every Alpine module already runs in a real chroot | hidden |

## From the phone's handoff notes

| Note | Status |
|---|---|
| 5.1 module passwords | done |
| 5.2 Jellyfin encoder | done |
| 5.3 library folders | done (files keep the owner root; readable by user poco) |
| 5.4 container packaging | done: `fuse-overlayfs` optional dependency, clear message, `--cgroups=split` |
| 5.5 start order | done |
| 5.6 ports 80 and 53 | done |
| 5.7 server sleeps with the phone | Homedroid's side done: opt-in switch on the Root page, off by default (sleep inhibitor and `/run/homedroid/keep-awake`); the phone's sleep script has to check the file |
| 5.8 keep the phone smooth | done: every module in `homedroid.slice` (CPU and disk weight 20, memory soft limit 70%), installs at weight 10 and nice 10; per-module limits later |
| 5.9 smaller points | done: zram-generator, charge control message, update checks; Wi-Fi watchdog still to test with you |
| 10 security hardening per unit | later, module by module, tested on the phone |
