"""Add sha256 hashes to pinned requirement lock files.

Usage: python3 scripts/lock_hashes.py requirements/ci.lock requirements/release.lock

Every ``name==version`` line gets one ``--hash=sha256:...`` continuation per
file PyPI lists for that version. Comments are kept, existing hashes are
replaced, and any other requirement line is refused.
"""

import json
import re
import sys
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path

PIN = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([A-Za-z0-9._+!-]+)$")
HASH_LINE = re.compile(r"^\s+--hash=sha256:[0-9a-f]{64}(\s*\\)?$")
INDEX = "https://pypi.org/pypi"


def fetch_hashes(name: str, version: str) -> list[str]:
    url = f"{INDEX}/{urllib.parse.quote(name)}/{urllib.parse.quote(version)}/json"
    with urllib.request.urlopen(url, timeout=30) as response:  # nosec B310
        files = json.load(response)["urls"]
    return sorted({item["digests"]["sha256"] for item in files})


def render(text: str, fetcher: Callable[[str, str], list[str]]) -> str:
    out: list[str] = []
    for raw in text.splitlines():
        line = raw.rstrip()
        if HASH_LINE.match(line):
            continue
        if not line or line.startswith("#"):
            out.append(line)
            continue
        match = PIN.match(line.rstrip(" \\"))
        if not match:
            raise ValueError(f"not a name==version pin: {line!r}")
        hashes = fetcher(match.group(1), match.group(2))
        if not hashes:
            raise ValueError(f"PyPI lists no files for {line!r}")
        out.append(f"{match.group(1)}=={match.group(2)} \\")
        out.extend(
            f"    --hash=sha256:{digest}" + (" \\" if i < len(hashes) - 1 else "")
            for i, digest in enumerate(hashes)
        )
    return "\n".join(out) + "\n"


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__, file=sys.stderr)
        return 2
    for name in argv:
        path = Path(name)
        path.write_text(render(path.read_text(), fetch_hashes))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
