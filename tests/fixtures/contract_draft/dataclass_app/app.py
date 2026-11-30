import json
from dataclasses import dataclass, field
from typing import TypedDict


@dataclass
class Verdict:
    label: str
    confidence: float
    reasons: list[str] = field(default_factory=list)


class Summary(TypedDict, total=False):
    title: str


def read(text: str) -> Verdict:
    body = text.strip().removeprefix("```json").removesuffix("```")
    return Verdict(**json.loads(body))
