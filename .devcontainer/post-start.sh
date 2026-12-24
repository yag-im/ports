#!/usr/bin/env bash

# qemu requirement (runs on every container start)
# -D daemonizes properly, so the process survives after the lifecycle command exits
/usr/bin/pulseaudio --check || /usr/bin/pulseaudio -D --disallow-module-loading --log-level=2 --disallow-exit --exit-idle-time=-1 --high-priority=yes --realtime=yes
