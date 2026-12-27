#!/usr/bin/env python3
"""Write the build's version into every file that states it.

Usage: python3 scripts/stamp_version.py X.Y.Z

Pins to the published version (`action.yml`, examples, docs) are not written.
"""

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
JSON_LINE = r'^(\s*"version": ")[^"\n]*(",?)$'
# File, the pattern around its version, and how many times the file states it.
TARGETS = (
    ("llm_preflight/__init__.py", r'^(__version__ = ")[^"\n]*(")$', 1),
    ("pyproject.toml", r'^(version = ")[^"\n]*(")$', 1),
    ("server.json", JSON_LINE, 2),
    ("plugins/llm-preflight/.codex-plugin/plugin.json", JSON_LINE, 1),
    ("plugins/llm-preflight/.claude-plugin/plugin.json", JSON_LINE, 1),
)


def stamped(version: str) -> dict[Path, str]:
    """The new text of every target; raises before anything is written."""
    texts = {}
    for name, pattern, expected in TARGETS:
        path = ROOT / name
        text, found = re.subn(
            pattern,
            rf"\g<1>{version}\g<2>",
            path.read_text(encoding="utf-8"),
            flags=re.MULTILINE,
        )
        if found != expected:
            raise ValueError(f"{name}: {found} version lines, expected {expected}")
        texts[path] = text
    return texts


def main(arguments: list[str]) -> int:
    if len(arguments) != 1 or not re.fullmatch(
        r"\d+\.\d+\.\d+", arguments[0], re.ASCII
    ):
        print("usage: stamp_version.py X.Y.Z", file=sys.stderr)
        return 2
    try:
        texts = stamped(arguments[0])
    except (OSError, ValueError) as error:
        print(f"nothing written: {error}", file=sys.stderr)
        return 1
    for path, text in texts.items():
        path.write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
