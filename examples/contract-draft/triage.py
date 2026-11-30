"""A small support-triage app: the model a draft contract is read from."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class Triage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    product: str
    priority: Literal["high", "medium", "low"]
    score: int = Field(ge=1, le=5)
    tags: list[str] = Field(min_length=1)
    note: str = ""


def parse(reply_text: str) -> Triage:
    """The app reads the model reply as raw JSON, so a fenced reply fails."""
    return Triage.model_validate_json(reply_text)
