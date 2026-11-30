from enum import Enum
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field
from openai import OpenAI


class Priority(str, Enum):
    HIGH = "high"
    LOW = "low"


class Address(BaseModel):
    city: str
    zip_code: Optional[str] = None


class Ticket(BaseModel):
    model_config = ConfigDict(extra="forbid")

    product: str
    priority: Priority
    kind: Literal["bug", "ask"]
    score: int = Field(ge=1, le=5)
    tags: list[str] = Field(min_length=1, max_length=3)
    address: Address
    note: str = "n/a"


def classify(text: str) -> Ticket:
    client = OpenAI()
    reply = client.chat.completions.create(
        model="gpt-x", messages=[], response_format=Ticket
    )
    return Ticket.model_validate_json(reply.choices[0].message.content)
