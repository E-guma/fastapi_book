from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints


class User(BaseModel):
    """Public user profile returned by the API."""

    model_config = ConfigDict(str_strip_whitespace=True)

    id: UUID | None = None  # Assigned by the database; ignored on input.
    name: str = Field(min_length=1, max_length=64, pattern=r"\S")
    role: Literal["user", "admin"] = "user"
    disabled: bool = Field(default=False, strict=True)
    email: str | None = None
    email_verified: bool = Field(default=False, strict=True)
    picture: str | None = None


class UserCreate(User):
    """Registration payload containing the plain-text password."""

    password: Annotated[
        str, StringConstraints(strip_whitespace=False, min_length=8, max_length=128)
    ]


class UserInDB(User):
    """User record persisted to the database, including the password hash."""

    hash: str
    google_sub: str | None = None

class GoogleUserInfo(BaseModel):
    """Verified claims extracted from Google's ID token."""

    sub: str = Field(min_length=1, max_length=255)
    email: str | None = None
    email_verified: bool = Field(default=False, strict=True)
    name: str | None = None
    picture: str | None = None
