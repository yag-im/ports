#!/usr/bin/env bash

# qemu requirement
# --start daemonizes and is a no-op if pulseaudio is already running
/usr/bin/pulseaudio --start --disallow-module-loading --log-level=2 --disallow-exit --exit-idle-time=-1 --high-priority=yes --realtime=yes
