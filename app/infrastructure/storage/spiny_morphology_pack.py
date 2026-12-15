"""The morphologies' spiny morphology packs in the cache, read by the API and built by the jobs.

A pack is built the first time it is asked for and kept in the cache until the cache is cleared.
Its directory holds the pack once `.ready` is there, or `.no-pack` with the reason it never will. A
new format version is a new directory, so packs of the previous one are built again.

A pack is keyed by its asset's id. The cache is shared by every user, and an asset's sha256 is the
one its uploader declared where the upload was multipart, so a key by digest would let one user's
file stand in for another's.

Nothing here imports the worker's dependencies: the API runs the failure callback of a build whose
worker died, when it cleans up the registry of started jobs.
"""

import json
import os
from contextlib import suppress
from dataclasses import asdict, dataclass
from pathlib import Path
from uuid import UUID

from entitysdk.common import ProjectContext
from loguru import logger
from rq import Callback, Retry
from rq.exceptions import DuplicateJobError
from rq.job import Job

from app.config.settings import settings
from app.constants import DIR_LOCK_FILE_NAME, MAX_JOB_TIMEOUT, READY_MARKER_FILE_NAME
from app.context import cid_var
from app.domains.cell_morphology.spiny_morphology_pack import (
    SPINY_MORPHOLOGY_PACK_VERSION,
    NoSpinyMorphologyPackReason,
)
from app.infrastructure.redis import redis_client
from app.infrastructure.rq import JobQueue, get_queue
from app.infrastructure.storage import uuid_subpath, write_atomically
from app.infrastructure.storage.build_outcome import (
    BUILD_RESULT_TTL,
    LIVE_STATUSES,
    BuildOutcome,
    outcome_in_files,
)
from app.infrastructure.storage.epoch import CacheKind, epoch_dir_name
from app.job import JobFn

PACK_FILE_NAME = "pack.smpack"
PACK_INFO_FILE_NAME = "pack.json"
NO_PACK_FILE_NAME = ".no-pack"

# Files up to this size are built on `low`, in one worker's share of a shared task: one of 282 MB
# peaks at 0.72 GB
SMALL_SOURCE_BYTES = 300 * 2**20
# No pack is built of a larger file
MAX_SOURCE_BYTES = 2 * 2**30

# The most bytes a build's file may be read into, as h5py reads it, by queue. Files are
# gzip-compressed: the sample of 282 MB holds 487 MB of data and peaks at 0.72 GB, 1.5 times its
# data. A file at the limit of `low` holding as much would peak near 0.9 GB; `4cpu-16gb` allows
# three times a 2 GiB file, about 9 GB at the peak.
SMALL_SOURCE_DATA_BYTES = 2 * SMALL_SOURCE_BYTES
MAX_SOURCE_DATA_BYTES = 3 * MAX_SOURCE_BYTES

BUILD_QUEUES = (JobQueue.LOW, JobQueue.CPU4_MEM16)

# A build that failed after its retry is not tried again for this long. Files that can't be read
# are refused, so what fails here is mostly transient
FAILED_BUILD_TTL = 60 * 60

# A user whose build was refused the file is not queued another for this long: its token had expired
# in the queue, or they may not read the file, and each poll would queue one again
REFUSED_BUILD_TTL = 10 * 60

# The next build of a pack whose build was refused the file, queued within this long, goes to the
# front of its queue: it waited its turn already, and at the back a token could expire again
WAITED_TTL = 60 * 60

# How long a request that queues a build keeps the others from queueing the same one, at most
ENQUEUE_GUARD_SECONDS = 10


@dataclass(frozen=True)
class PackInfo:
    size: int
    sha256: str
    # The byte ranges of the pack's parts, end excluded, by name
    parts: dict[str, list[int]]


def pack_dir(epoch: str, asset_id: UUID, version: int = SPINY_MORPHOLOGY_PACK_VERSION) -> Path:
    """The directory of the pack of the spines asset in the given epoch of the cache. Not
    created.
    """
    return (
        settings.STORAGE_PATH
        / CacheKind.SPINY_MORPHOLOGY_PACK.value
        / epoch_dir_name(epoch)
        / f"v{version}"
        / uuid_subpath(asset_id)
    )


def read_pack_info(directory: Path) -> PackInfo | None:
    """The pack's info, None if it is not ready."""
    if not (directory / READY_MARKER_FILE_NAME).exists():
        return None
    try:
        return PackInfo(**json.loads((directory / PACK_INFO_FILE_NAME).read_text()))
    except (OSError, ValueError, TypeError):
        logger.warning(
            f"The spiny morphology pack in {directory} is ready but its info can't be read"
        )
        return None


def read_no_pack_reason(directory: Path) -> NoSpinyMorphologyPackReason | None:
    try:
        return NoSpinyMorphologyPackReason(
            json.loads((directory / NO_PACK_FILE_NAME).read_text())["reason"]
        )
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError):
        logger.warning(f"The no-pack marker in {directory} can't be read")
        return NoSpinyMorphologyPackReason.INVALID_FILE


def read_outcome(directory: Path) -> BuildOutcome | None:
    return outcome_in_files(directory, read_pack_info, read_no_pack_reason)


def write_pack_info(directory: Path, info: PackInfo) -> None:
    write_atomically(directory / PACK_INFO_FILE_NAME, json.dumps(asdict(info)))


def write_no_pack(directory: Path, reason: NoSpinyMorphologyPackReason, details: str) -> None:
    write_atomically(
        directory / NO_PACK_FILE_NAME, json.dumps({"reason": reason.value, "details": details})
    )


def build_queue(source_bytes: int) -> JobQueue:
    return JobQueue.LOW if source_bytes <= SMALL_SOURCE_BYTES else JobQueue.CPU4_MEM16


def download_limit(queue: JobQueue) -> int:
    """The most bytes a build on the queue downloads: the size entitycore gives may not be the
    file's.
    """
    return SMALL_SOURCE_BYTES if queue == JobQueue.LOW else MAX_SOURCE_BYTES


def data_limit(queue: JobQueue) -> int:
    """The most bytes the file of a build on the queue may be read into: a compressed file
    expands, and one of a few KB can declare any size.
    """
    return SMALL_SOURCE_DATA_BYTES if queue == JobQueue.LOW else MAX_SOURCE_DATA_BYTES


def _refused_key(epoch: str, asset_id: UUID, user: str) -> str:
    return f"spiny-morphology-pack:refused:{epoch}:{asset_id}:{user}"


def _waited_key(epoch: str, asset_id: UUID) -> str:
    return f"spiny-morphology-pack:waited:{epoch}:{asset_id}"


def note_refused_build(epoch: str, asset_id: UUID, user: str) -> None:
    redis_client.set(_refused_key(epoch, asset_id, user), 1, ex=REFUSED_BUILD_TTL)
    redis_client.set(_waited_key(epoch, asset_id), 1, ex=WAITED_TTL)


def was_refused_build(epoch: str, asset_id: UUID, user: str) -> bool:
    return bool(redis_client.exists(_refused_key(epoch, asset_id, user)))


def build_job_id(epoch: str, asset_id: UUID, queue: JobQueue) -> str:
    return (
        f"spiny-morphology-pack-{epoch}-v{SPINY_MORPHOLOGY_PACK_VERSION}-{asset_id}-{queue.value}"
    )


def remove_build_leftovers(job: Job, connection, exc_type, exc_value, traceback) -> None:
    """The failure callback of a build: frees the pack's lock and removes the partial files.

    It runs as the morphology pack's does, in the worker's work horse or in whichever process cleans
    up the started jobs after the worker died.
    """
    try:
        # The version the job was queued for, which a deploy may have changed since
        directory = pack_dir(job.kwargs["epoch"], job.kwargs["asset_id"], job.kwargs["version"])
        for path in [directory / DIR_LOCK_FILE_NAME, *directory.glob("*.tmp")]:
            with suppress(FileNotFoundError):
                os.unlink(path)
    except Exception:
        # Raised, it would stop the cleanup of the started jobs before the retry is queued
        logger.exception(f"Could not remove what the spiny morphology pack build {job.id} left")

    logger.error(
        f"Spiny morphology pack build {job.id} failed with {exc_type.__name__}: {exc_value}"
    )


def enqueue_build(
    queue: JobQueue,
    *,
    epoch: str,
    morphology_id: UUID,
    asset_id: UUID,
    user: str,
    access_token: str,
    project_context: ProjectContext,
) -> Job | None:
    """Queue the build of the pack of the morphology's asset for the user, by their token's
    subject, unless a job of the same id is already queued or running. Returns the job queued, None
    if there was one already. It goes to the front of the queue if a build of the pack was refused
    the file since `WAITED_TTL`.
    """
    rq_queue = get_queue(queue)
    job_id = build_job_id(epoch, asset_id, queue)

    # Else a request could delete the job another one has just queued in place of a finished one
    guard = f"spiny-morphology-pack:enqueue:{job_id}"
    if not redis_client.set(guard, 1, nx=True, ex=ENQUEUE_GUARD_SECONDS):
        return None

    try:
        previous = rq_queue.fetch_job(job_id)
        if previous is not None:
            if previous.get_status(refresh=False) in LIVE_STATUSES:
                return None
            # Fields a new job does not set would be kept from the previous one
            previous.delete()

        at_front = bool(redis_client.delete(_waited_key(epoch, asset_id)))
        return rq_queue.enqueue(
            JobFn.RUN_SPINY_MORPHOLOGY_PACK,
            job_id=job_id,
            unique=True,
            at_front=at_front,
            # Else RQ describes the job by its call, the user's token included, and logs it
            description=f"Spiny morphology pack of {morphology_id}, asset {asset_id}",
            kwargs={
                "morphology_id": morphology_id,
                "asset_id": asset_id,
                "version": SPINY_MORPHOLOGY_PACK_VERSION,
                "epoch": epoch,
                "queue": queue.value,
                "user": user,
                "access_token": access_token,
                "project_context": project_context,
            },
            job_timeout=MAX_JOB_TIMEOUT,
            retry=Retry(max=1),
            on_failure=Callback(remove_build_leftovers),
            failure_ttl=FAILED_BUILD_TTL,
            result_ttl=BUILD_RESULT_TTL,
            meta={"cid": cid_var.get()},
        )
    except DuplicateJobError:
        return None
    finally:
        redis_client.delete(guard)
