from pydantic import BaseModel, ConfigDict, Field


class Creature(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    name: str = Field(min_length=1, pattern=r"\S")
    country: str
    area: str
    description: str
    aka: str
