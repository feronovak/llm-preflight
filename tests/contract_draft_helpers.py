import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _app(tmp_path: Path, source: str, name: str = "app.py") -> Path:
    (tmp_path / name).write_text(textwrap.dedent(source), encoding="utf-8")
    return tmp_path


def _schema(report):
    return report["config"]["prompts"][0]["validation"]["json_schema"]


def _rules(report):
    return {rule["path"]: rule for rule in report["rules"]}


# --- JSON Schema file target and --responses ---------------------------------

SCHEMA_FILE = """\
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "title": "Ticket",
  "type": "object",
  "required": ["product", "priority"],
  "additionalProperties": false,
  "properties": {
    "product": {"type": "string", "description": "what broke"},
    "priority": {"type": "string", "enum": ["low", "high"]},
    "score": {"type": "number", "minimum": 0, "maximum": 1},
    "tags": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 4}
  }
}
"""


def _schema_app(tmp_path, text=SCHEMA_FILE, name="schema.json"):
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / name).write_text(text, encoding="utf-8")
    return tmp_path


def _files(tmp_path: Path, files: dict[str, str]) -> Path:
    for name, source in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        _app(tmp_path, source, name)
    return tmp_path


def _not_inferred(report):
    return [item["construct"] for item in report["not_inferred"]]


_HEADER = "from pydantic import BaseModel\n\n"
_MODEL = "class Base(BaseModel):\n    {}: int\n\n"
_MID = "class Mid(Base):\n    z: int\n"


_OWN = _HEADER + _MODEL.format("own")


def _from_base(report):
    """What the draft of Mid takes from Base, through its base or its field."""
    found = _schema(report)["properties"]
    return [
        *found.get("f", {}).get("properties", {}),
        *(k for k in found if k not in "zf"),
    ]
