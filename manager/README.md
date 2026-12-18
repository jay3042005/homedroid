# Homedroid Manager

A native Flutter app for managing a Homedroid server from another Android phone. It talks to Homedroid's JSON API on the dashboard port (8800) directly, with no web view.

## What it covers

- Sign in with the dashboard password (admin or view-only); several phones can be saved.
- Overview: CPU, battery, temperature, memory, storage, network, uptime, services and logs.
- Modules: install, update, turn on or off, connection and login details, clear data, remove.
- Deploys: create from a Git repo, redeploy, restart, logs, delete.
- Domains: add, edit, check and delete domains.
- More: root features and their settings, services and logs, Homedroid updates, Tailscale, restart.

## Build

```sh
cd manager
flutter pub get
flutter build apk --release --target-platform android-arm64
```

The release build is signed with the local debug key; set up your own key in `android/app/build.gradle.kts` for builds you share.
