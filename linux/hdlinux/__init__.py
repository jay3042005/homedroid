"""Homedroid for Linux: runs Homedroid's module catalog and dashboard on a phone that boots Linux.

The Android app (app/) stays the reference. This package reuses its assets unchanged:
dashboard.html, apps.json, resources.json, media-stack.sh and the helper scripts. Modules run in
the same Alpine rootfs the app uses, but under systemd (RootDirectory=) instead of proot, and
OCI-image modules run under podman instead of Homedroid's own image unpacker.
"""

VERSION = "0.1.0-linux"
