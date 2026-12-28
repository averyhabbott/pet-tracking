"""Puts the firmware on a tag plugged into this machine by USB, then gives the tag its WiFi details.

PlatformIO builds and writes the firmware (install.sh sets it up). The firmware holds no secrets: the WiFi
details go to the tag over the same cable, and the tag then proves they work by reaching this server.
"""
import json
import os
import re
import subprocess
import threading
import time
from pathlib import Path

import serial
from serial.tools import list_ports

TAG = Path(__file__).resolve().parents[1] / "tag"
PIO = TAG / ".venv" / "bin" / "pio"
# Each screen size has its own USB chip (Elecrow's schematics; checked on both boards).
USB_VENDOR, USB_CHIPS = 0x1A86, {0x7522: "crowpanel_213", 0x7523: "crowpanel_42"}
BOARDS = {"crowpanel_213": '2.13"', "crowpanel_42": '4.2"'}
SETUP_SECONDS, CONNECT_SECONDS = 30, 75

_lock = threading.Lock()
_job = {"state": "idle"}


def plugged_in() -> list[dict]:
    """Boards on this machine's USB ports. The screen size is a guess from the USB chip."""
    return [{"port": p.device, "board": USB_CHIPS[p.pid]} for p in sorted(list_ports.comports())
            if p.vid == USB_VENDOR and p.pid in USB_CHIPS]


def ready() -> bool:
    return PIO.exists()


def job() -> dict:
    """What the running or last flash is doing: state is idle, running, done or failed."""
    with _lock:
        return dict(_job)


def update(**values) -> None:
    with _lock:
        _job.update(values)


def clear() -> None:
    with _lock:
        if _job["state"] != "running":
            _job.clear()
            _job["state"] = "idle"


def start(port: str, board: str, wifi: dict) -> bool:
    """Begin in the background. False if a tag is already being flashed."""
    with _lock:
        if _job["state"] == "running":
            return False
        _job.clear()
        _job.update(state="running", step="Preparing the firmware", percent=None)
    threading.Thread(target=run, args=(port, board, wifi), daemon=True).start()
    return True


def run(port: str, board: str, wifi: dict) -> None:
    try:
        write(port, board)
        mac = set_up(port, wifi)
        update(state="done", step="Ready", mac=mac)
    except Problem as e:
        update(state="failed", error=str(e))
    except Exception as e:  # a page that says "running" forever would be worse
        print(f"flash: {e!r}", flush=True)
        update(state="failed", error="The USB connection was lost. Check the cable and try again.")


class Problem(Exception):
    """Something the person at the tag can act on."""


def write(port: str, board: str) -> None:
    command = [str(PIO), "run", "-d", str(TAG), "-e", board, "-t", "upload", "--upload-port", port]
    lines = []
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace",
                          env={**os.environ, "NO_COLOR": "1"}) as p:
        for line in p.stdout:
            lines.append(line)
            done = re.search(r"([\d.]+) ?%", line)
            if "Writing at" in line and done:
                update(step="Writing the firmware", percent=round(float(done[1])))
    if p.returncode:
        print("".join(lines[-30:]), flush=True)
        text = "".join(lines)
        raise Problem("The firmware didn't build. The details are in the server's log." if "Writing at" not in text and "Connecting" not in text
                      else "The tag didn't answer. Unplug it, plug it back in and try again.")


def set_up(port: str, wifi: dict) -> str:
    """Send the WiFi details until the tag confirms them, then wait for it to reach this server."""
    update(step="Sending the WiFi details", percent=None)
    message = b"SETUP " + json.dumps(wifi, ensure_ascii=False).encode() + b"\n"
    with serial.Serial(port, 115200, timeout=0.5) as tag:
        tag.dtr, tag.rts = False, True  # restart it, so it is awake and listening
        time.sleep(0.1)
        tag.rts = False
        mac, end = None, time.monotonic() + SETUP_SECONDS
        while not mac:
            if time.monotonic() > end:
                raise Problem("The firmware is on the tag, but the tag didn't take the WiFi details. Try again.")
            tag.write(message)
            for line in replies(tag, 1):
                found = re.search(r"SETUP OK ([0-9A-F:]{17})", line)
                if found:
                    mac = found[1].lower()
                    break
        update(step="Waiting for the tag to connect", mac=mac)
        joined = False
        for line in replies(tag, CONNECT_SECONDS):
            joined = joined or "wifi: connected" in line
            if "sync: ok" in line:
                return mac
            if "sync: FAILED" in line:
                break
        raise Problem("The tag joined the WiFi but couldn't reach the Pi. It will keep trying." if joined else
                      "The tag couldn't join the WiFi. Check the network name and password below. The network must be 2.4 GHz.")


def replies(tag, seconds: float):
    """Lines from the tag, until the time is up."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        line = tag.readline()
        if line:
            yield line.decode("utf-8", "replace")


# --- WiFi details ---------------------------------------------------------
# In their own file, readable only by this user, so they stay out of the nightly backup.
def wifi_file(database: str) -> Path:
    return Path(database).with_name("tag-wifi.json")


def load_wifi(database: str) -> dict | None:
    try:
        return json.loads(wifi_file(database).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None


def save_wifi(database: str, name: str, password: str) -> None:
    path = wifi_file(database)
    with open(path, "w", encoding="utf-8", opener=lambda p, flags: os.open(p, flags, 0o600)) as f:
        json.dump({"ssid": name, "pass": password}, f, ensure_ascii=False)
