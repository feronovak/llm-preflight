from pydantic import BaseModel


class One(BaseModel):
    a: str


class Two(BaseModel):
    b: int


def run(text: str):
    One.model_validate_json(text)
    Two.model_validate_json(text)
