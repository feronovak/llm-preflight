from typing import Union

from pydantic import BaseModel, field_validator


class Item(BaseModel):
    name: str
    value: Union[int, str]

    @field_validator("name")
    @classmethod
    def clean(cls, v):
        return v.strip()


def run(text: str):
    return Item.model_validate_json(text)
