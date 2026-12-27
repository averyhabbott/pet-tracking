"""Read the broadcasts of Govee H5075 temperature and humidity sensors."""
NAME_TYPES, MANUFACTURER = (0x08, 0x09), 0xFF
COMPANY = b"\x88\xec"


def decode(data: bytes) -> tuple[str, dict | None]:
    """The name and the reading in one broadcast. Either can be missing."""
    name, reading, at = "", None, 0
    while at < len(data) and data[at]:
        kind, value = data[at + 1:at + 2], data[at + 2:at + 1 + data[at]]
        at += 1 + data[at]
        if at > len(data):
            break  # cut short
        if kind and kind[0] in NAME_TYPES:
            name = "".join(c for c in value.decode("utf-8", "replace") if c.isprintable())[:40]
        elif kind and kind[0] == MANUFACTURER and value[:2] == COMPANY:
            reading = climate(value[2:])
    return name, reading


def climate(b: bytes) -> dict | None:
    # A zero, three bytes holding both numbers, the battery, and a zero.
    if len(b) != 6 or b[0]:
        return None
    n = int.from_bytes(b[1:4], "big")
    below_zero, n = n & 0x800000, n & 0x7FFFFF
    celsius, humidity = n // 1000 / 10 * (-1 if below_zero else 1), n % 1000 / 10
    if not -40 <= celsius <= 100 or b[4] & 0x7F > 100:
        return None
    return {"temp_f": round(celsius * 9 / 5 + 32, 1), "humidity": humidity, "battery": b[4] & 0x7F}
