"""Writes include/secrets.h (git-ignored) from the repo's .env before each build."""
import re
from pathlib import Path

Import("env")  # noqa: F821 - provided by PlatformIO

project = Path(env.subst("$PROJECT_DIR"))  # noqa: F821
source = project.parent / ".env"
if not source.is_file():
    raise SystemExit(f"Missing {source}. Copy .env.example to .env and fill it in.")

values = {}
for line in source.read_text(encoding="utf-8-sig").splitlines():
    m = re.match(r"\s*(?:export\s+)?(\w+)\s*=\s*(.*?)\s*$", line)
    if m:
        v = m[2]
        values[m[1]] = v[1:-1] if len(v) > 1 and v[0] == v[-1] and v[0] in "\"'" else v

missing = [k for k in ("HOSTNAME", "WIFI_SSID", "WIFI_PASS") if not values.get(k)]
if missing:
    raise SystemExit(f"Missing in .env: {', '.join(missing)}")


def c_string(text):
    # Octal escapes are safe for quotes, backslashes and non-ASCII characters.
    return '"' + "".join(f"\\{b:03o}" for b in text.encode("utf-8")) + '"'


header = "// Generated from .env. Do not commit.\n#pragma once\n" + "".join(
    f"#define {name} {c_string(values[key])}\n"
    for name, key in (("SERVER_HOST", "HOSTNAME"), ("WIFI_SSID", "WIFI_SSID"), ("WIFI_PASS", "WIFI_PASS")))
target = project / "include" / "secrets.h"
if not target.is_file() or target.read_text(encoding="ascii") != header:
    target.write_text(header, encoding="ascii")
