"""Listen for Govee temperature sensors over Bluetooth and save their readings.

Runs as its own service on the Pi (see install.sh). READ-ONLY: it puts the radio in passive
scanning, which never transmits. It doesn't connect to anything, pair or send commands to a
device, and it must stay that way: Govee outlets that animals depend on are in range.

The only commands here go to the Pi's own radio: how to listen, start and stop.
"""
import errno
import fcntl
import os
import signal
import socket
import struct
import time
from contextlib import closing

import db
import govee
import readings as history

SAVE_EVERY = 5
FORGET_AFTER = 24 * 60 * 60  # sensors nobody added
SILENCE = 120  # no broadcast from anything for this long means the radio stopped listening

HCIDEVUP = 0x400448C9  # _IOW('H', 201, int)
SOL_HCI, HCI_FILTER = 0, 2
COMMAND, EVENT = 0x01, 0x04
COMMAND_COMPLETE, LE_META, ADVERTISING_REPORT = 0x0E, 0x3E, 0x02
SET_SCAN_PARAMETERS, SET_SCAN_ENABLE = 0x200B, 0x200C
PASSIVE = 0x00
# In 0.625 ms steps: listen 60 ms of every 200, leaving radio time for WiFi, which shares the chip.
INTERVAL, WINDOW = 320, 96


def command(sock, opcode: int, data: bytes) -> int:
    """Send one command to the Pi's own radio and return its status."""
    sock.send(struct.pack("<BHB", COMMAND, opcode, len(data)) + data)
    end = time.monotonic() + 5
    while time.monotonic() < end:
        p = sock.recv(260)
        if p[0] == EVENT and p[1] == COMMAND_COMPLETE and struct.unpack_from("<H", p, 4)[0] == opcode:
            return p[6]
    raise TimeoutError(f"The radio didn't answer command {opcode:#06x}.")


def stop(sock) -> None:
    command(sock, SET_SCAN_ENABLE, bytes([0, 0]))


def start() -> socket.socket:
    sock = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_RAW, socket.BTPROTO_HCI)
    try:
        fcntl.ioctl(sock, HCIDEVUP, 0)
    except OSError as e:
        if e.errno != errno.EALREADY:
            raise
    sock.bind((0,))
    events = 1 << COMMAND_COMPLETE | 1 << LE_META
    sock.setsockopt(SOL_HCI, HCI_FILTER, struct.pack("<IIIH2x", 1 << EVENT, events & 0xFFFFFFFF, events >> 32, 0))
    sock.settimeout(1)
    try:
        stop(sock)  # fails harmlessly if it wasn't scanning
        if status := command(sock, SET_SCAN_PARAMETERS, struct.pack("<BHHBB", PASSIVE, INTERVAL, WINDOW, 0, 0)):
            raise RuntimeError(f"The radio refused passive scanning (status {status:#04x}).")
        if status := command(sock, SET_SCAN_ENABLE, bytes([1, 0])):
            raise RuntimeError(f"The radio didn't start listening (status {status:#04x}).")
    except BaseException:
        sock.close()
        raise
    return sock


def reports(packet: bytes):
    """(address, data, signal) for each broadcast in one packet from the radio."""
    if len(packet) < 5 or packet[0] != EVENT or packet[1] != LE_META or packet[3] != ADVERTISING_REPORT:
        return
    at = 5
    for _ in range(packet[4]):
        if at + 9 > len(packet):
            return
        size = packet[at + 8]
        data, end = packet[at + 9:at + 9 + size], at + 9 + size
        if end >= len(packet):
            return
        yield ":".join(f"{b:02x}" for b in reversed(packet[at + 2:at + 8])), data, struct.unpack_from("b", packet, end)[0]
        at = end + 1


def listen(database: str) -> None:
    sock = start()
    print("Listening for sensors (passive, nothing is sent).", flush=True)
    names, latest = {}, {}
    last_any = last_save = time.monotonic()
    try:
        while True:
            try:
                packet = sock.recv(260)
            except TimeoutError:
                packet = b""
            now = time.monotonic()
            for address, data, rssi in reports(packet):
                last_any = now
                name, reading = govee.decode(data)
                if name and (reading or address in names):
                    names[address] = name
                if reading:
                    names.setdefault(address, "")
                    latest[address] = dict(reading, address=address, rssi=rssi, at=int(time.time()))
            if now - last_any > SILENCE:
                raise RuntimeError("Heard nothing for two minutes. Restarting.")
            if latest and now - last_save >= SAVE_EVERY:
                save(database, [dict(r, name=names[a]) for a, r in latest.items()])
                latest, last_save = {}, now
    finally:
        try:
            stop(sock)
        except (OSError, TimeoutError):
            pass
        sock.close()


def save(database: str, readings: list[dict]) -> None:
    with closing(db.connect(database)) as con, closing(history.connect(database)) as past:
        for r in readings:
            db.hear(con, r)
            sensor = con.execute("SELECT animal_id FROM sensors WHERE address = ?", (r["address"],)).fetchone()
            if sensor:
                history.save(past, r["address"], sensor["animal_id"], r["at"], r["temp_f"], r["humidity"])
        past.commit()
        con.execute("DELETE FROM heard WHERE read_at < ?", (int(time.time()) - FORGET_AFTER,))
        con.commit()


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: exit(0))
    listen(os.environ["PET_DB"])
