from enum import StrEnum

from pydantic import BaseModel

# The format version of the packs this server builds, the one in their header
SPINY_MORPHOLOGY_PACK_VERSION = 1


class SpinyMorphologyPackState(StrEnum):
    READY = "ready"
    BUILDING = "building"
    # Never built: the reason says why
    REFUSED = "refused"
    # The build and its retry failed, it is not tried again for a while
    FAILED = "failed"


class NoSpinyMorphologyPackReason(StrEnum):
    NO_SPINES = "no_spines"
    TOO_LARGE = "too_large"
    INVALID_FILE = "invalid_file"
    # The legacy layout, without head and neck splits or spine types
    UNSUPPORTED_FORMAT = "unsupported_format"


class SpinyMorphologyPackStatus(BaseModel):
    state: SpinyMorphologyPackState
    # Of a ready pack
    size: int | None = None
    sha256: str | None = None
    # The byte ranges of the pack's parts, end excluded, by name
    parts: dict[str, list[int]] | None = None
    # Of a build waiting in its queue
    queue_position: int | None = None
    # Of a refused one
    reason: NoSpinyMorphologyPackReason | None = None
