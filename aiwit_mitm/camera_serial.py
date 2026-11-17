#!/usr/bin/env python3
"""camera_serial.py - run commands/scripts on the BT60 Plus over the UART.

The camera's UART is normally /dev/ttyUSB0 at 115200 8N1 with a root shell.
This helper does not need ADB or network: it writes a small shell script to
/tmp on the camera, executes it, and prints the output.

Examples:
    ./camera_serial.py status
    ./camera_serial.py run "pidof ciapp; ifconfig"
    ./camera_serial.py script camera_stay_awake.sh live
    ./camera_serial.py stay-awake
    ./camera_serial.py push camera_setup.sh /mnt/UDISK/camera_setup.sh

Close picocom/minicom before using this helper; only one process can own the
serial port.

The target shell is BusyBox ash. The helper uses only `cat`, `chmod`, `sh`,
`echo`, `pidof`, `ifconfig`, `route` and `/proc`, which are present on the
stock firmware.
"""

from __future__ import annotations

import argparse
import os
import re
import shlex
import sys
import time
import uuid
from pathlib import Path

try:
    import serial
except ImportError:  # pragma: no cover
    print("[-] pyserial is missing: python3 -m pip install pyserial", file=sys.stderr)
    raise SystemExit(1)

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
LOG_NOISE = (
    "fua_video_qrcode_run",
    "common_i_amr2pcm",
    "common_i_pcm8kto16k",
    "play_audio_amr_2",
    "fua_audio_play_set_volume",
    "fua_video_set_encoder_level",
    "fua_set_day_night_mod",
    "change to day mode",
)


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text.replace("\r", ""))


def clean(text: str, *, keep_logs: bool = False) -> str:
    text = strip_ansi(text)
    if keep_logs:
        return text
    lines = []
    for line in text.splitlines():
        stripped = line.strip()
        if any(noise in line for noise in LOG_NOISE):
            continue
        if stripped in ("root@(none):/#", "root@(none):/# "):
            continue
        # The helper's own marker/echo lines. The marker is deliberately split
        # as M=__AIWIT; N=<uuid> so it does not appear in the echoed input.
        if stripped.startswith("M=__AIWIT; N="):
            continue
        if stripped.startswith("M=") and "N=" in stripped and "__AIWIT" in stripped:
            continue
        if "__AIWIT" in stripped or "_AIWIT_" in stripped:
            continue
        if stripped.startswith("root@(none):/#"):
            continue
        if stripped.startswith("echo \"$M\"_\"$N\""):
            continue
        if "echo \"$M\"" in stripped and "\"$N\"" in stripped:
            continue
        if stripped.startswith("fua_video_qrcode"):
            continue
        lines.append(line)
    return "\n".join(lines).strip()


class CameraError(RuntimeError):
    pass


class CameraSerial:
    def __init__(self, port: str, baud: int, timeout: float = 15.0) -> None:
        self.port = port
        self.baud = baud
        self.timeout = timeout
        try:
            self.ser = serial.Serial(
                port=port,
                baudrate=baud,
                bytesize=serial.EIGHTBITS,
                parity=serial.PARITY_NONE,
                stopbits=serial.STOPBITS_ONE,
                timeout=0.2,
                write_timeout=2.0,
            )
        except serial.SerialException as exc:
            raise CameraError(
                f"cannot open {port}: {exc}\n"
                f"Close picocom/minicom first. Check owner with: fuser -v {port}"
            ) from exc
        # On the BT60 the USB-UART DTR/RTS lines are wired to the SoC reset.
        # Asserting them on open power-cycles the camera and eats PIR events.
        self.ser.dtr = False
        self.ser.rts = False
        time.sleep(0.2)
        self.ser.reset_input_buffer()

    def close(self) -> None:
        try:
            self.ser.close()
        except Exception:
            pass

    def _read_until(self, marker: bytes, timeout: float) -> tuple[bytes, int | None]:
        buf = bytearray()
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                chunk = self.ser.read(4096)
            except serial.SerialException as exc:
                raise CameraError(f"serial read failed: {exc}") from exc
            if chunk:
                buf.extend(chunk)
                if marker in buf:
                    before, after = bytes(buf).split(marker, 1)
                    # The marker is followed by ":<rc>".
                    match = re.match(rb":(-?\d+)", after)
                    rc = int(match.group(1)) if match else None
                    return before, rc
            else:
                time.sleep(0.05)
        return bytes(buf), None

    def command(self, command: str, *, timeout: float | None = None, keep_logs: bool = False) -> tuple[str, int | None]:
        marker = f"__AIWIT_{uuid.uuid4().hex}"
        prefix, suffix = marker.split("_", 1)
        payload = (
            f"{command}\n"
        ).encode()
        marker_cmd = (
            f"M={prefix}; N={suffix}; echo \"$M\"_\"$N\":$?\n"
        ).encode()
        try:
            self.ser.write(payload)
            self.ser.flush()
            time.sleep(0.12)
            self.ser.write(marker_cmd)
            self.ser.flush()
        except serial.SerialException as exc:
            raise CameraError(f"serial write failed: {exc}") from exc
        raw, rc = self._read_until(marker.encode(), timeout or self.timeout)
        # Drain the prompt/remaining bytes briefly.
        time.sleep(0.1)
        try:
            raw += self.ser.read(4096)
        except serial.SerialException:
            pass
        output = clean(raw.decode("utf-8", "replace"), keep_logs=keep_logs)
        # Drop the shell's echo of the command itself.
        lines = output.splitlines()
        if lines and lines[0].strip() == command.strip():
            lines = lines[1:]
        return "\n".join(lines).strip(), rc

    def script(
        self,
        content: str,
        args: list[str],
        *,
        remote_name: str = "aiwit_remote.sh",
        timeout: float | None = None,
        keep_logs: bool = False,
        keep_remote: bool = False,
    ) -> tuple[str, int | None]:
        delimiter = f"__AIWIT_HEREDOC_{uuid.uuid4().hex}__"
        while delimiter in content:
            delimiter = f"__AIWIT_HEREDOC_{uuid.uuid4().hex}__"
        remote = f"/tmp/{remote_name}"
        quoted_args = " ".join(shlex.quote(a) for a in args)
        marker = f"__AIWIT_{uuid.uuid4().hex}"
        prefix, suffix = marker.split("_", 1)
        script = content.replace("\r\n", "\n").replace("\r", "\n")
        if not script.endswith("\n"):
            script += "\n"
        payload = (
            f"cat > {remote} <<'{delimiter}'\n"
            f"{script}"
            f"{delimiter}\n"
            f"chmod +x {remote}\n"
            f"sh {remote} {quoted_args}\n"
            f"M={prefix}; N={suffix}; echo \"$M\"_\"$N\":$?\n"
        )
        try:
            self.ser.write(payload.encode())
            self.ser.flush()
        except serial.SerialException as exc:
            raise CameraError(f"serial write failed: {exc}") from exc
        raw, rc = self._read_until(marker.encode(), timeout or (self.timeout * 2))
        time.sleep(0.1)
        try:
            raw += self.ser.read(4096)
        except serial.SerialException:
            pass
        if not keep_remote:
            try:
                self.ser.write(f"rm -f {remote}\n".encode())
                self.ser.flush()
            except serial.SerialException:
                pass
        return clean(raw.decode("utf-8", "replace"), keep_logs=keep_logs), rc

    def push_text(self, content: str, remote: str, *, timeout: float | None = None) -> tuple[str, int | None]:
        delimiter = f"__AIWIT_HEREDOC_{uuid.uuid4().hex}__"
        while delimiter in content:
            delimiter = f"__AIWIT_HEREDOC_{uuid.uuid4().hex}__"
        marker = f"__AIWIT_{uuid.uuid4().hex}"
        prefix, suffix = marker.split("_", 1)
        body = content.replace("\r", "")
        if not body.endswith("\n"):
            body += "\n"
        payload = (
            f"cat > {remote} <<'{delimiter}'\n"
            f"{body}"
            f"{delimiter}\n"
            f"M={prefix}; N={suffix}; echo \"$M\"_\"$N\":$?\n"
        )
        try:
            self.ser.write(payload.encode())
            self.ser.flush()
        except serial.SerialException as exc:
            raise CameraError(f"serial write failed: {exc}") from exc
        raw, rc = self._read_until(marker.encode(), timeout or self.timeout)
        return clean(raw.decode("utf-8", "replace")), rc


def wait_for_prompt(cam: CameraSerial, timeout: float = 5.0) -> bool:
    """Return True if the camera answers with a shell prompt."""
    try:
        cam.ser.write(b"\n")
        cam.ser.flush()
    except serial.SerialException:
        return False
    deadline = time.time() + timeout
    buf = bytearray()
    while time.time() < deadline:
        try:
            chunk = cam.ser.read(4096)
        except serial.SerialException:
            return False
        if chunk:
            buf.extend(chunk)
            if b"root@(none):/#" in buf or b"# " in buf:
                return True
        else:
            time.sleep(0.05)
    return False


def wake_and_wait_for_prompt(cam: CameraSerial, timeout: float = 25.0) -> bool:
    """Poke the camera console UART until its shell answers.

    This is only a bench/initial-setup helper. The production live-preview
    path uses the network (cmd server + UDP relay) and never depends on the
    UART being connected.
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            cam.ser.write(b"\n")
            cam.ser.flush()
        except serial.SerialException:
            return False
        try:
            chunk = cam.ser.read(4096)
        except serial.SerialException:
            return False
        if chunk and (b"root@(none):/#" in chunk or b"# " in chunk):
            return True
        time.sleep(0.4)
    return False


def open_camera(args: argparse.Namespace) -> CameraSerial:
    cam = CameraSerial(args.port, args.baud, args.timeout)
    if not wait_for_prompt(cam, timeout=1.5):
        if not wake_and_wait_for_prompt(cam, timeout=25.0):
            cam.close()
            raise CameraError(
                "no shell prompt after wake attempts. Check that the camera is "
                "powered, the UART TX/RX are not swapped, and the baud rate is "
                "115200."
            )
    return cam


def print_result(output: str, rc: int | None) -> int:
    if output:
        print(output)
    if rc is None:
        print("[-] no command-completion marker (timeout)", file=sys.stderr)
        return 2
    if rc != 0:
        print(f"[-] remote exit code: {rc}", file=sys.stderr)
        return rc
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    cam = open_camera(args)
    try:
        commands = [
            "echo user=$USER; grep '^Uid:' /proc/self/status",
            "uname -a",
            "cat /proc/uptime",
            "pidof ciapp",
            "ifconfig",
            "route -n",
            "cat /etc/resolv.conf",
        ]
        for command in commands:
            output, rc = cam.command(command, keep_logs=args.keep_logs)
            print(f"$ {command}")
            print(output if output else "(no output)")
            print()
    finally:
        cam.close()
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    cam = open_camera(args)
    try:
        rc_all = 0
        for command in args.cmd:
            output, rc = cam.command(command, keep_logs=args.keep_logs)
            print(f"$ {command}")
            print(output if output else "(no output)")
            print()
            if rc not in (0, None):
                rc_all = rc
        return rc_all
    finally:
        cam.close()


def cmd_script(args: argparse.Namespace) -> int:
    path = Path(args.path)
    if not path.is_file():
        print(f"[-] local script not found: {path}", file=sys.stderr)
        return 1
    content = path.read_text(encoding="utf-8", errors="replace")
    cam = open_camera(args)
    try:
        output, rc = cam.script(
            content,
            args.args,
            remote_name=args.remote_name or path.name,
            timeout=args.timeout,
            keep_logs=args.keep_logs,
            keep_remote=args.keep_remote,
        )
        if not args.keep_logs:
            script_lines = [line.strip() for line in content.splitlines() if len(line.strip()) >= 4]
            filtered = []
            for line in output.splitlines():
                stripped = line.strip()
                if stripped.startswith("> "):
                    continue
                if stripped.startswith(("cat > /tmp/", "chmod +x /tmp/", "sh /tmp/")):
                    continue
                if "AIWIT" in stripped or "HEREDOC" in stripped:
                    continue
                if stripped in script_lines:
                    continue
                # Echoed heredoc fragments are often line-wrapped/truncated;
                # drop any fragment that is a substring of a script line.
                if len(stripped) >= 8 and any(stripped in s for s in script_lines):
                    continue
                filtered.append(line)
            output = "\n".join(filtered).strip()
        return print_result(output, rc)
    finally:
        cam.close()


def cmd_stay_awake(args: argparse.Namespace) -> int:
    local = Path(__file__).with_name("camera_stay_awake.sh")
    if not local.is_file():
        print(f"[-] missing helper: {local}", file=sys.stderr)
        return 1
    args.path = str(local)
    args.args = [args.mode]
    args.remote_name = "camera_stay_awake.sh"
    args.keep_remote = False
    if getattr(args, "watch", False):
        args.timeout = 4.0
    if not getattr(args, "watch", False):
        return cmd_script(args)

    # The camera may reset before the script is uploaded. Keep retrying the
    # live patch over one or more boot cycles until it reports success.
    while True:
        try:
            rc = cmd_script(args)
            if rc == 0:
                return 0
        except CameraError as exc:
            print(f"[-] {exc}; retrying", file=sys.stderr)
        except serial.SerialException as exc:
            print(f"[-] serial: {exc}; retrying", file=sys.stderr)
        except Exception as exc:  # noqa: BLE001 - keep the watcher alive
            print(f"[-] {type(exc).__name__}: {exc}; retrying", file=sys.stderr)
        time.sleep(0.2)


def cmd_push(args: argparse.Namespace) -> int:
    path = Path(args.local)
    if not path.is_file():
        print(f"[-] local file not found: {path}", file=sys.stderr)
        return 1
    try:
        content = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        print("[-] binary files are not supported over this text helper; use adb/network", file=sys.stderr)
        return 1
    cam = open_camera(args)
    try:
        output, rc = cam.push_text(content, args.remote, timeout=args.timeout)
        return print_result(output, rc)
    finally:
        cam.close()


def cmd_shell(args: argparse.Namespace) -> int:
    cam = open_camera(args)
    try:
        print("Camera shell over UART. Type 'exit' or Ctrl-D to quit.")
        while True:
            try:
                line = input("camera> ")
            except EOFError:
                print()
                break
            if line.strip() in ("exit", "quit"):
                break
            output, rc = cam.command(line, keep_logs=args.keep_logs)
            if output:
                print(output)
            if rc not in (0, None):
                print(f"[-] exit code: {rc}", file=sys.stderr)
    finally:
        cam.close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run commands and scripts on the BT60 Plus over /dev/ttyUSB0",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("--port", default="/dev/ttyUSB0")
    parser.add_argument("--baud", type=int, default=115200)
    parser.add_argument("--timeout", type=float, default=15.0)
    parser.add_argument("--keep-logs", action="store_true", help="do not filter camera app log lines")
    sub = parser.add_subparsers(dest="command", required=True)

    status = sub.add_parser("status", help="show camera id/network/ciapp status")
    status.set_defaults(func=cmd_status)

    run = sub.add_parser("run", help="run one or more commands")
    run.add_argument("--cmd", action="append", required=True, help="command to run (repeatable)")
    run.set_defaults(func=cmd_run)

    script = sub.add_parser("script", help="upload a local shell script and run it")
    script.add_argument("path")
    script.add_argument("args", nargs=argparse.REMAINDER)
    script.add_argument("--remote-name")
    script.add_argument("--keep-remote", action="store_true")
    script.set_defaults(func=cmd_script)

    stay = sub.add_parser("stay-awake", help="run camera_stay_awake.sh on the camera")
    stay.add_argument("--mode", choices=("live", "persistent", "boot", "unboot", "verify", "restore"), default="live")
    stay.add_argument("--watch", action="store_true",
                      help="retry the live patch across boot/reset cycles until it succeeds")
    stay.set_defaults(func=cmd_stay_awake)

    push = sub.add_parser("push", help="copy a text file to the camera")
    push.add_argument("local")
    push.add_argument("remote")
    push.set_defaults(func=cmd_push)

    shell = sub.add_parser("shell", help="small interactive command shell over UART")
    shell.set_defaults(func=cmd_shell)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except CameraError as exc:
        print(f"[-] {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\n[-] interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
