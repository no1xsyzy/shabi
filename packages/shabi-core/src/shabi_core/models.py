"""A release is one edition of a work. Every edition belongs to one group."""

from dataclasses import dataclass
from typing import Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, JsonValue


class ReleaseGroup(BaseModel):
    model_config = ConfigDict(validate_assignment=True, extra="forbid")

    id: UUID = Field(default_factory=uuid4)
    title: str = Field(min_length=1)
    external_ids: dict[str, str] = Field(default_factory=dict)
    metadata: dict[str, dict[str, JsonValue]] = Field(default_factory=dict)


class Episode(BaseModel):
    """An edition's position within its group. Revisions retain distinct release IDs."""

    number: float = Field(ge=0, allow_inf_nan=False)
    kind: Literal["EP", "SP", "OP", "ED"] = "EP"
    revision: int = Field(default=1, ge=1)
    title: str = ""


class MediaRef(BaseModel):
    """Storage-owned content identity and optional display names for scrapers."""

    id: UUID
    names: list[str] = Field(default_factory=list)


@dataclass(frozen=True)
class MediaFile:
    key: str
    name: str
    size: int
    modified: int


@dataclass(frozen=True)
class StorageUsage:
    label: str
    total: int
    free: int
    media: int
    logical: int
    files: int
    by_media: dict[UUID, int]


class Release(BaseModel):
    model_config = ConfigDict(validate_assignment=True, extra="forbid")

    id: UUID = Field(default_factory=uuid4)
    group: ReleaseGroup
    title: str = Field(min_length=1)
    episode: Episode | None = None
    external_ids: dict[str, str] = Field(default_factory=dict)
    source: str | None = Field(default=None, repr=False)
    scrape_hints: dict[str, str] = Field(default_factory=dict)
    progress: float = Field(default=0, ge=0, le=1)
    media: MediaRef | None = None
    # A plugin owns its namespace. Unknown namespaces must survive a round trip.
    metadata: dict[str, dict[str, JsonValue]] = Field(default_factory=dict)
