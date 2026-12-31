"""Listen for Govee temperature sensors and outlets over Bluetooth and save what they say.

Runs as its own service on the Pi (see install.sh). READ-ONLY: it doesn't connect to anything,
pair or send commands to a device, and it must stay that way unless Avery decides otherwise:
animals depend on the outlets.

Most of the time the radio scans passively, which never transmits. Once a minute it asks the
outlets, and nothing else, for the rest of their broadcast with a standard scan request, because
that's the only place they say whether they're on. A scan request can't switch anything.

The only commands here go to the Pi's own radio: how to listen, start and stop.

Why the outlets can't be switched from here (it's a power struggle we're currently losing):
an H5082 ignores commands until it's logged in to with its own key, and it only gives out that
key while someone presses a button on it. Nobody has done that. To add control, going by
https://github.com/virtuald/govee-ble-plugs (none of this has been tried on our outlets):
  1. Avery agrees to lift the read-only rule (PLAN.md).
  2. Pair once with each outlet: connect, turn on notifications for characteristic
     00010203-0405-0607-0809-0a0b0c0d2b10, write aa b1 to ...2b11, and have someone press the
     button. The answer aa b1 01 carries the key. The press may also switch the outlet, and
     pairing might stop the Govee app's own Bluetooth control until it's paired there again.
  3. Keep each key out of this public repo and out of the backup.
  4. For each command: connect, log in with 33 b2 + key, then write 33 01 and one of 22 (left on),
     20 (left off), 11 (right on) or 10 (right off). Every message is padded with zeros to 19
     bytes and ends with a checksum, all 19 combined with XOR. Then read the state to confirm.
The radio can't be used for connections by this raw socket code, so that needs a Bluetooth
library such as bleak, and to take turns with the scanning here.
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

LIVE_EVERY = 5  # while someone is adding a sensor; otherwise once a minute, which is easier on the memory card
FORGET_AFTER = 24 * 60 * 60  # sensors and outlets nobody added
ASK_EVERY, ASK_FOR = 60, 5  # seconds; asking ends early once every outlet has answered
SILENCE = 120  # no broadcast from anything for this long means the radio stopped listening

HCIDEVUP = 0x400448C9  # _IOW('H', 201, int)
SOL_HCI, HCI_FILTER = 0, 2
COMMAND, EVENT = 0x01, 0x04
COMMAND_COMPLETE, LE_META, ADVERTISING_REPORT = 0x0E, 0x3E, 0x02
SET_SCAN_PARAMETERS, SET_SCAN_ENABLE = 0x200B, 0x200C
CLEAR_LISTED, ADD_LISTED = 0x2010, 0x2011
PASSIVE, ACTIVE = 0x00, 0x01
ANYONE, LISTED = 0x00, 0x01  # who to listen to, and so who gets asked
ANSWER = 0x04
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


def scan(sock, how: int, who: int) -> None:
    stop(sock)  # fails harmlessly if it wasn't scanning
    if status := command(sock, SET_SCAN_PARAMETERS, struct.pack("<BHHBB", how, INTERVAL, WINDOW, 0, who)):
        raise RuntimeError(f"The radio refused the scan settings (status {status:#04x}).")
    if status := command(sock, SET_SCAN_ENABLE, bytes([1, 0])):
        raise RuntimeError(f"The radio didn't start listening (status {status:#04x}).")


def ask(sock, outlets: dict[str, int]) -> None:
    """Ask only these outlets (address: address type) for their state. Nothing else is heard meanwhile."""
    stop(sock)
    if status := command(sock, CLEAR_LISTED, b""):
        raise RuntimeError(f"The radio didn't clear its list (status {status:#04x}).")
    for address, kind in outlets.items():
        if command(sock, ADD_LISTED, bytes([kind]) + bytes.fromhex(address.replace(":", ""))[::-1]):
            print("The radio's list is full. Not every outlet can be asked.", flush=True)
            break
    scan(sock, ACTIVE, LISTED)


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
        scan(sock, PASSIVE, ANYONE)
    except BaseException:
        sock.close()
        raise
    return sock


def reports(packet: bytes):
    """(address, address type, whether it's an answer, data, signal) for each broadcast in one packet from the radio."""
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
        yield (":".join(f"{b:02x}" for b in reversed(packet[at + 2:at + 8])), packet[at + 1], packet[at] == ANSWER, data,
               struct.unpack_from("b", packet, end)[0])
        at = end + 1


def listen(database: str) -> None:
    sock = start()
    print("Listening for sensors and outlets.", flush=True)
    names, latest, unsaved, answered = {}, {}, [], []
    outlets, answers, asking = {}, {}, None  # asking: when to stop waiting for answers
    last_asked = time.monotonic() - ASK_EVERY + 10  # time to hear their names first
    last_any = last_live = time.monotonic()
    minute, pruned = int(time.time()) // 60, None
    try:
        while True:
            try:
                packet = sock.recv(260)
            except TimeoutError:
                packet = b""
            now = time.monotonic()
            for address, kind, answer, data, rssi in reports(packet):
                last_any = now
                name, reading = govee.decode(data)
                if govee.is_outlet(name):
                    outlets[address], names[address] = kind, name
                elif answer and address in outlets and (state := govee.outlet_state(data)) is not None:
                    answers[address] = dict(address=address, name=names[address], state=state, at=int(time.time()))
                if name and (reading or address in names):
                    names[address] = name
                if reading:
                    names.setdefault(address, "")
                    latest[address] = dict(reading, address=address, rssi=rssi, at=int(time.time()))
                    unsaved.append(latest[address])
            if now - last_any > SILENCE:
                raise RuntimeError("Heard nothing for two minutes. Restarting.")
            if asking and (now >= asking or len(answers) == len(outlets)):
                scan(sock, PASSIVE, ANYONE)
                save_outlets(database, list(answers.values()))
                answered += answers.values()
                asking = None
            elif not asking and outlets and now - last_asked >= ASK_EVERY:
                answers, last_asked, asking = {}, now, now + ASK_FOR
                ask(sock, outlets)
            new_minute = int(time.time()) // 60 != minute
            if new_minute or now - last_live >= LIVE_EVERY and db.adding(database):
                save_latest(database, [dict(r, name=names[a]) for a, r in latest.items()])
                latest, last_live = {}, now
            if new_minute:
                minute = int(time.time()) // 60
                save_history(database, unsaved, answered, prune=pruned != minute // 1440)
                unsaved, answered, pruned = [], [], minute // 1440
    finally:
        try:
            stop(sock)
        except (OSError, TimeoutError):
            pass
        sock.close()


def save_latest(database: str, readings: list[dict]) -> None:
    if not readings:
        return
    with closing(db.connect(database)) as con:
        for r in readings:
            db.hear(con, r)
        con.execute("DELETE FROM heard WHERE read_at < ?", (int(time.time()) - FORGET_AFTER,))
        con.commit()


def save_outlets(database: str, answers: list[dict]) -> None:
    if not answers:
        return
    with closing(db.connect(database)) as con:
        for r in answers:
            db.hear_outlet(con, r)
        con.execute("DELETE FROM heard_outlets WHERE read_at < ?", (int(time.time()) - FORGET_AFTER,))
        con.commit()


def save_history(database: str, readings: list[dict], answers: list[dict], prune: bool) -> None:
    """Add the last minute's readings and answers from sensors and outlets that were added, all in one write."""
    with closing(db.connect(database)) as con:
        animals = dict(con.execute("SELECT address, animal_id FROM sensors WHERE address IS NOT NULL").fetchall())
        outlets = con.execute("SELECT p.address, s.side, s.animal_id FROM sockets s JOIN outlet_pairs p ON p.id = s.pair_id").fetchall()
    readings = [r for r in readings if r["address"] in animals]
    answers = [(r, side, animal_id) for r in answers for address, side, animal_id in outlets if address == r["address"]]
    if not readings and not answers and not prune:
        return
    with closing(history.connect(database)) as past:
        for r in readings:
            history.save(past, r["address"], animals[r["address"]], r["at"], r["temp_f"], r["humidity"])
        for r, side, animal_id in answers:
            history.save_outlet(past, r["address"], side, animal_id, r["at"], bool(r["state"] & db.SIDES[side]))
        if prune:
            history.prune(past, int(time.time()))
        past.commit()


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: exit(0))
    listen(os.environ["PET_DB"])
