"""Camera addresses and logins, and the check that a camera sends video.

They're kept in video/cameras.json next to the database, as go2rtc's list of streams: <stream> is low
quality and <stream>_hd is high. The file is separate from the database so the logins aren't backed up.
Systemd restarts go2rtc whenever the file changes (install.sh).
"""
import hashlib
import ipaddress
import json
import os
import re
import secrets
import socket
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

SERVICE = "pet-tracking-video"
RTSP_PORT, RELAY_PORT = 554, 1984
QUALITIES = {"": "stream2", "_hd": "stream1"}  # Tapo's names for low and high quality
LOCK = threading.Lock()


class CameraError(Exception):
    """Why a camera can't be used, in words for the page."""


def cameras_file(database: str) -> Path:
    return Path(database).with_name("video") / "cameras.json"


def _streams(database: str) -> dict:
    try:
        return json.loads(cameras_file(database).read_text())["streams"]
    except FileNotFoundError:
        return {}


def saved(database: str) -> dict:
    """{stream: (ip, username, password)} for every camera that's set up."""
    found = {}
    for name, url in _streams(database).items():
        if not name.endswith("_hd"):
            u = urlsplit(url)
            found[name] = (u.hostname, unquote(u.username), unquote(u.password))
    return found


def new_stream() -> str:
    return "cam-" + secrets.token_hex(4)


def save(database: str, stream: str, camera: tuple | None) -> bool:
    """Set a camera's (ip, username, password), or remove it with None. False if the video didn't restart."""
    with LOCK:
        streams = _streams(database)
        for suffix, path in QUALITIES.items():
            if camera:
                ip, user, password = camera
                streams[stream + suffix] = f"rtsp://{quote(user, safe='')}:{quote(password, safe='')}@{ip}:{RTSP_PORT}/{path}"
            else:
                streams.pop(stream + suffix, None)
        target = cameras_file(database)
        target.parent.mkdir(mode=0o700, exist_ok=True)
        new, before = target.with_suffix(".new"), _run_id()
        new.unlink(missing_ok=True)
        with os.fdopen(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
            json.dump({"streams": streams}, f, indent=1)
            f.flush()
            os.fsync(f.fileno())
        new.replace(target)
        return _restarted(before)


def _run_id() -> str:
    """Changes each time go2rtc is started."""
    try:
        return subprocess.run(["systemctl", "show", "-p", "InvocationID", "--value", SERVICE],
                              capture_output=True, text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _restarted(before: str) -> bool:
    for _ in range(40):
        if _run_id() not in ("", before):
            try:
                socket.create_connection(("127.0.0.1", RELAY_PORT), 1).close()
                return True
            except OSError:
                pass
        time.sleep(0.2)
    return False


def home_address(text: str) -> str:
    try:
        ip = ipaddress.IPv4Address(text)
    except ValueError:
        raise CameraError("Enter the camera's IP address, such as 192.168.1.20.") from None
    if not ip.is_private or ip.is_loopback or ip.is_unspecified or ip.is_link_local:
        raise CameraError("That isn't an address on your home network.")
    return str(ip)


def check(ip: str, user: str, password: str) -> None:
    """Log in to the camera and ask for both of its streams. Raises CameraError if either is missing."""
    try:
        for path in QUALITIES.values():
            status = _describe(ip, path, user, password)
            if status == 401:
                raise CameraError("The camera didn't accept that username and password. Use the Camera Account "
                                  "from step 1, not your Tapo app login.")
            if status != 200:
                raise CameraError(f"The camera answered but didn't offer any video (code {status}). "
                                  "Restart the camera and try again.")
    except ConnectionRefusedError:
        raise CameraError(f"Something answered at {ip}, but its video is turned off. Finish step 1, wait a minute "
                          "and try again. If it's already done, check that this is the camera's address.") from None
    except OSError:
        raise CameraError(f"The Pi can't reach a camera at {ip}. Check the address, and that the camera is on "
                          "and connected to the home WiFi.") from None


def _describe(ip: str, path: str, user: str, password: str) -> int:
    url = f"rtsp://{ip}:{RTSP_PORT}/{path}"
    status, reply = _ask(ip, url, "")
    digest = re.search(r"^WWW-Authenticate: *Digest (.*)$", reply, re.I | re.M)
    if status != 401 or not digest:
        return status
    given = dict(re.findall(r'(\w+)="([^"]*)"', digest[1]))
    realm, nonce = given.get("realm", ""), given.get("nonce", "")
    who, what = _md5(f"{user}:{realm}:{password}"), _md5(f"DESCRIBE:{url}")
    return _ask(ip, url, f'Authorization: Digest username="{user}", realm="{realm}", nonce="{nonce}", '
                         f'uri="{url}", response="{_md5(f"{who}:{nonce}:{what}")}"\r\n')[0]


def _ask(ip: str, url: str, extra: str) -> tuple[int, str]:
    with socket.create_connection((ip, RTSP_PORT), 5) as s:
        s.sendall(f"DESCRIBE {url} RTSP/1.0\r\nCSeq: 1\r\nAccept: application/sdp\r\n{extra}\r\n".encode())
        reply = b""
        while b"\r\n\r\n" not in reply and len(reply) < 16384 and (part := s.recv(4096)):
            reply += part
    text = reply.decode("utf-8", "replace").replace("\r\n", "\n")
    found = re.match(r"RTSP/1\.\d (\d{3})", text)
    return int(found[1]) if found else 0, text


def _md5(text: str) -> str:
    return hashlib.md5(text.encode()).hexdigest()
