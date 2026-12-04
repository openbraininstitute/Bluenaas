import hashlib
import os
import tempfile
from http import HTTPStatus
from pathlib import Path
from uuid import UUID

from entitysdk import Client, ProjectContext
from entitysdk.exception import EntitySDKError
from entitysdk.models import CellMorphology
from entitysdk.utils.http import HTTPStatusError
from filelock import FileLock, Timeout
from loguru import logger

from app.config.settings import settings
from app.constants import DIR_LOCK_FILE_NAME, READY_MARKER_FILE_NAME
from app.core.spiny_morphology_pack.build import build_spiny_morphology_pack_file
from app.core.spiny_morphology_pack.source import InvalidSourceError
from app.domains.cell_morphology.spiny_morphology_pack import (
    SPINY_MORPHOLOGY_PACK_VERSION,
    NoSpinyMorphologyPackReason,
)
from app.infrastructure.storage import rm_dir
from app.infrastructure.storage.epoch import CacheKind, current_epoch
from app.infrastructure.storage.spiny_morphology_pack import (
    MAX_SOURCE_BYTES,
    NO_PACK_FILE_NAME,
    PACK_FILE_NAME,
    PackInfo,
    pack_dir,
    write_no_pack,
    write_pack_info,
)


def _is_settled(directory: Path) -> bool:
    return (directory / READY_MARKER_FILE_NAME).exists() or (directory / NO_PACK_FILE_NAME).exists()


def _is_refused(ex: EntitySDKError) -> bool:
    cause = ex.__cause__
    return isinstance(cause, HTTPStatusError) and cause.response.status_code in (
        HTTPStatus.UNAUTHORIZED,
        HTTPStatus.FORBIDDEN,
    )


def _build(
    morphology_id: UUID,
    asset_id: UUID,
    directory: Path,
    *,
    job_id: str,
    client: Client,
) -> None:
    """Build the pack, or leave the reason there is none."""
    # On the task's own disk, which goes with the task if it is killed
    staged = Path(tempfile.mkdtemp(prefix="spiny-morphology-pack-"))
    try:
        try:
            source = client.download_file(
                entity_id=morphology_id,
                entity_type=CellMorphology,
                asset_id=asset_id,
                output_path=staged,
            )
        except EntitySDKError as ex:
            if not _is_refused(ex):
                raise
            # The token of the request that queued it, expired since: not a failure, which would
            # keep everyone from the pack, so that the next request queues it with its own
            logger.info(f"The spiny morphology pack build of {asset_id} was refused the file: {ex}")
            return
        # The size in entitycore may not be the file's
        size = source.stat().st_size
        if size > MAX_SOURCE_BYTES:
            write_no_pack(
                directory, NoSpinyMorphologyPackReason.TOO_LARGE, f"The file holds {size} bytes"
            )
            return
        try:
            pack = build_spiny_morphology_pack_file(source)
        except InvalidSourceError as ex:
            logger.info(f"No spiny morphology pack of {morphology_id}, asset {asset_id}: {ex}")
            write_no_pack(directory, NoSpinyMorphologyPackReason.INVALID_FILE, str(ex))
            return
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


def build_spiny_morphology_pack(
    morphology_id: UUID,
    asset_id: UUID,
    *,
    version: int,
    epoch: str,
    job_id: str,
    access_token: str,
    project_context: ProjectContext,
) -> None:
    """Build the pack of the morphology's spines asset into the cache, unless it is there or
    another build holds it.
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

    client = Client(
        api_url=str(settings.ENTITYCORE_URI),
        project_context=project_context,
        token_manager=access_token,
    )
    try:
        if not _is_settled(directory):
            _build(morphology_id, asset_id, directory, job_id=job_id, client=client)
    finally:
        lock.release()
