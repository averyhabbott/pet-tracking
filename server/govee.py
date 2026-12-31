"""Read the broadcasts of Govee H5075 temperature and humidity sensors and H5082 outlet pairs."""
NAME_TYPES, MANUFACTURER = (0x08, 0x09), 0xFF
COMPANY = b"\x88\xec"
OUTLET_COMPANY = b"\x43\x88"


def decode(data: bytes) -> tuple[str, dict | None]:
    """The name and the reading in one broadcast. Either can be missing."""
    name, reading = "", None
    for kind, value in fields(data):
        if kind in NAME_TYPES:
            name = "".join(c for c in value.decode("utf-8", "replace") if c.isprintable())[:40]
        elif kind == MANUFACTURER and value[:2] == COMPANY:
            reading = climate(value[2:])
    return name, reading


def fields(data: bytes):
    at = 0
    while at < len(data) and data[at]:
        end = at + 1 + data[at]
        if end > len(data):
            return  # cut short
        yield data[at + 1], data[at + 2:end]
        at = end


def is_outlet(name: str) -> bool:
    return name.startswith("ihoment_H5082_")


def outlet_state(data: bytes) -> int | None:
    """What an H5082 says when asked: 2 is the left outlet on, 1 the right, 3 both, 0 neither.

    Other Govee devices answer in the same layout, so check is_outlet first.
    """
    for kind, value in fields(data):
        if kind == MANUFACTURER and value[:6] == OUTLET_COMPANY + b"\xec\x00\x02\x01" and len(value) > 6 and value[6] <= 3:
            return value[6]
    return None


def app_mac(address: str) -> str:
    """The MAC address the Govee app shows. It's the WiFi one, just below the Bluetooth one we hear."""
    return (int(address.replace(":", ""), 16) - 1).to_bytes(6, "big").hex(":").upper()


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
