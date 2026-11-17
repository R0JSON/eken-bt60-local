#!/bin/sh
# run_on_camera.sh - upload a local shell script to the camera over UART and run it.
#
# Usage:
#   ./run_on_camera.sh camera_stay_awake.sh live
#   ./run_on_camera.sh camera_setup.sh 192.168.201.1 192.168.201.142 eonet
#
# The camera must be awake and must expose a root shell on /dev/ttyUSB0
# (115200 8N1). Close picocom/minicom first; only one process may own the port.

DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
exec python3 "$DIR/camera_serial.py" script "$@"
