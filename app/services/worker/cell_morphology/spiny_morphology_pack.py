import hashlib
import os
import tempfile
from collections.abc import Generator
from enum import Enum, auto
from http import HTTPStatus
from pathlib import Path
from typing import cast
from uuid import UUID

from entitysdk import ProjectContext
from entitysdk.exception import EntitySDKError
from entitysdk.models import CellMorphology
from entitysdk.route import get_assets_endpoint
from entitysdk.utils.http import HTTPClient, HTTPStatusError, stream_response
from filelock import FileLock, Timeout
from loguru import logger

from app.config.settings import settings
from app.constants import DIR_LOCK_FILE_NAME, READY_MARKER_FILE_NAME
from app.core.spiny_morphology_pack.build import build_spiny_morphology_pack_file
from app.core.spiny_morphology_pack.source import (
    InvalidSourceError,
    SourceTooLargeError,
    UnsupportedFormatError,
)
from app.domains.cell_morphology.spiny_morphology_pack import (
    SPINY_MORPHOLOGY_PACK_VERSION,
    NoSpinyMorphologyPackReason,
)
from app.infrastructure.rq import JobQueue
from app.infrastructure.storage import rm_dir
from app.infrastructure.storage.epoch import CacheKind, current_epoch
from app.infrastructure.storage.spiny_morphology_pack import (
    NO_PACK_FILE_NAME,
    PACK_FILE_NAME,
    PackInfo,
    data_limit,
    download_limit,
    enqueue_build,
    note_refused_build,
    pack_dir,
    write_no_pack,
    write_pack_info,
)

# The name the file is downloaded to, never the asset's path, which its uploader chose
SOURCE_FILE_NAME = "source.h5"


class _OverLimitError(Exception):
    """A download stopped at the most bytes its build takes."""


class _Outcome(Enum):
    # Built, or the reason there is none left
    SETTLED = auto()
    # The user's token was refused the file
    REFUSED = auto()
    # Over what this queue's build takes, maybe not a larger one's
    TOO_LARGE_HERE = auto()


def _is_settled(directory: Path) -> bool:
    return (directory / READY_MARKER_FILE_NAME).exists() or (directory / NO_PACK_FILE_NAME).exists()


def _is_refused(ex: EntitySDKError) -> bool:
    cause = ex.__cause__
    return isinstance(cause, HTTPStatusError) and cause.response.status_code in (
        HTTPStatus.UNAUTHORIZED,
        HTTPStatus.FORBIDDEN,
    )


def _download(
    morphology_id: UUID,
    asset_id: UUID,
    target: Path,
    *,
    limit: int,
    access_token: str,
    project_context: ProjectContext,
) -> None:
    """Download the asset's file to `target`, stopping with `_OverLimitError` past `limit` bytes:
    the size in entitycore may not be the file's.
    """
    endpoint = get_assets_endpoint(
        api_url=str(settings.ENTITYCORE_URI),
        entity_type=CellMorphology,
        entity_id=morphology_id,
        asset_id=asset_id,
    )
    headers = {
        "Authorization": f"Bearer {access_token}",
        "project-id": str(project_context.project_id),
    }
    if project_context.virtual_lab_id:
        headers["virtual-lab-id"] = str(project_context.virtual_lab_id)

    size = 0
    with HTTPClient() as http_client, target.open("wb") as f:
        chunks = cast(
            Generator[bytes, None, None],
            stream_response(
                url=f"{endpoint}/download", method="GET", headers=headers, http_client=http_client
            ),
        )
        try:
            for chunk in chunks:
                size += len(chunk)
                if size > limit:
                    raise _OverLimitError(f"The file holds more than {limit} bytes")
                f.write(chunk)
        finally:
            # Closes the response, else read on until the generator is collected
            chunks.close()


def _build(
    morphology_id: UUID,
    asset_id: UUID,
    directory: Path,
    *,
    queue: JobQueue,
    job_id: str,
    access_token: str,
    project_context: ProjectContext,
) -> _Outcome:
    """Build the pack, or leave the reason there is none."""
    # On the task's own disk, which goes with the task if it is killed
    staged = Path(tempfile.mkdtemp(prefix="spiny-morphology-pack-"))
    source = staged / SOURCE_FILE_NAME
    try:
        try:
            _download(
                morphology_id,
                asset_id,
                source,
                limit=download_limit(queue),
                access_token=access_token,
                project_context=project_context,
            )
            pack = build_spiny_morphology_pack_file(source, max_bytes=data_limit(queue))
        except EntitySDKError as ex:
            if not _is_refused(ex):
                raise
            return _Outcome.REFUSED
        except (_OverLimitError, SourceTooLargeError) as ex:
            if queue == JobQueue.INTERACTIVE:
                logger.info(
                    f"The spiny morphology pack of {asset_id} is too large for {queue.value}: {ex}"
                )
                return _Outcome.TOO_LARGE_HERE
            write_no_pack(directory, NoSpinyMorphologyPackReason.TOO_LARGE, str(ex))
            return _Outcome.SETTLED
        except InvalidSourceError as ex:
            logger.warning(f"No spiny morphology pack of {morphology_id}, asset {asset_id}: {ex}")
            reason = (
                NoSpinyMorphologyPackReason.UNSUPPORTED_FORMAT
                if isinstance(ex, UnsupportedFormatError)
                else NoSpinyMorphologyPackReason.INVALID_FILE
            )
            write_no_pack(directory, reason, str(ex))
            return _Outcome.SETTLED
    finally:
        rm_dir(staged)

    tmp = directory / f"{PACK_FILE_NAME}.{job_id}.tmp"
    tmp.write_bytes(pack.data)
    os.replace(tmp, directory / PACK_FILE_NAME)
    write_pack_info(
        directory,
        PackInfo(
            size=len(pack.data), sha256=hashlib.sha256(pack.data).hexdigest(), parts=pack.parts
        ),
    )
    (directory / READY_MARKER_FILE_NAME).touch()
    logger.info(
        f"Spiny morphology pack of {morphology_id}, asset {asset_id} built, {len(pack.data)} bytes"
    )
    if pack.repairs:
        logger.warning(
            f"The spiny morphology {morphology_id}, asset {asset_id}, was built around faults in its"
            f" file: {'; '.join(map(str, pack.repairs))}"
        )
    return _Outcome.SETTLED


def build_spiny_morphology_pack(
    morphology_id: UUID,
    asset_id: UUID,
    *,
    version: int,
    epoch: str,
    queue: JobQueue,
    job_id: str,
    user: str,
    access_token: str,
    project_context: ProjectContext,
) -> None:
    """Build the pack of the morphology's spines asset into the cache, unless it is there or
    another build holds it.

    A build on `INTERACTIVE` of a file over what it takes is moved to `ONDEMAND`.
    """
    if version != SPINY_MORPHOLOGY_PACK_VERSION:
        # Queued by a server of another release: the next request queues it for this one
        logger.info(
            f"The spiny morphology pack build of {asset_id} was queued for version {version}"
        )
        return

    if current_epoch(CacheKind.SPINY_MORPHOLOGY_PACK) != epoch:
        # The next request for the pack queues it in the new epoch
        logger.info("The spiny morphology pack cache was cleared since the build was queued")
        return

    directory = pack_dir(epoch, asset_id)
    directory.mkdir(parents=True, exist_ok=True)
    if _is_settled(directory):
        return

    # Not waiting: the one holding the lock builds the same pack
    lock = FileLock(directory / DIR_LOCK_FILE_NAME)
    try:
        lock.acquire(timeout=0)
    except Timeout:
        logger.info(f"Another job is building the spiny morphology pack of {asset_id}")
        return

    try:
        outcome = _Outcome.SETTLED
        if not _is_settled(directory):
            outcome = _build(
                morphology_id,
                asset_id,
                directory,
                queue=queue,
                job_id=job_id,
                access_token=access_token,
                project_context=project_context,
            )
    finally:
        lock.release()

    if outcome == _Outcome.REFUSED:
        # Not a failure, which would keep everyone from the pack: only this user is not queued
        # another for a while, which each of their polls would. Their token expired in the queue,
        # or they may read the morphology but not its file.
        logger.warning(
            f"The spiny morphology pack build of {asset_id} was refused the file with the token of"
            f" the user {user}"
        )
        note_refused_build(epoch, asset_id, user)
    elif outcome == _Outcome.TOO_LARGE_HERE:
        # Queued once the lock is free, so the larger build doesn't find it held
        enqueue_build(
            JobQueue.ONDEMAND,
            epoch=epoch,
            morphology_id=morphology_id,
            asset_id=asset_id,
            user=user,
            access_token=access_token,
            project_context=project_context,
        )
