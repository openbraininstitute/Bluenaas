import time
from http import HTTPStatus
from uuid import UUID

from entitysdk.common import ProjectContext
from entitysdk.models import CellMorphology
from entitysdk.models.asset import Asset
from entitysdk.types import AssetLabel, AssetStatus
from fastapi.responses import FileResponse
from loguru import logger
from rq.job import JobStatus

from app.core.exceptions import AppError
from app.domains.cell_morphology.spiny_morphology_pack import (
    SPINY_MORPHOLOGY_PACK_VERSION,
    NoSpinyMorphologyPackReason,
    SpinyMorphologyPackState,
    SpinyMorphologyPackStatus,
)
from app.infrastructure.kc.auth import Auth
from app.infrastructure.rq import clean_up_abandoned_jobs, get_queue
from app.infrastructure.storage import refresh_dirs
from app.infrastructure.storage.epoch import CacheKind, ensure_epoch, get_epoch
from app.infrastructure.storage.spiny_morphology_pack import (
    BUILD_QUEUES,
    LIVE_STATUSES,
    MAX_SOURCE_BYTES,
    PACK_FILE_NAME,
    build_job_id,
    build_queue,
    enqueue_build,
    pack_dir,
    read_no_pack_reason,
    read_pack_info,
    was_refused_build,
)
from app.services.api.entitycore import get_entity_or_not_found, user_client
from app.utils.asyncio import run_async
from app.utils.expiring import Expiring, user_key

# How long a user's access to a morphology is taken as found, at most. A viewer reads a pack in many
# range requests, and each would ask entitycore again.
ACCESS_SECONDS = 60

# The spines asset of the morphologies users were found to have access to in the last
# ACCESS_SECONDS, as entitycore answers, in a 1-tuple as it may be None. Access taken away is seen
# once the entry is gone.
access_found: Expiring[tuple[Asset | None]] = Expiring()


def _error(message: str, status: HTTPStatus) -> AppError:
    return AppError(message=message, error_code=None, http_status_code=status)


def _get_spines_asset(
    morphology_id: UUID, *, auth: Auth, project_context: ProjectContext
) -> Asset | None:
    """The morphology's asset of its spines, None if it has none, as the user may see it. The
    cache is shared by everyone, so it is only read for a morphology the user has access to.

    An asset still uploading is taken as none: its build would read a file not all there and fail
    for everyone, for an hour.
    """
    key = user_key(auth.access_token, project_context, morphology_id)
    if found := access_found.get(key):
        return found[0]
    morphology = get_entity_or_not_found(
        user_client(auth.access_token, project_context),
        morphology_id,
        CellMorphology,
        message="Cell morphology not found",
    )
    asset = next(
        (
            a
            for a in morphology.assets or []
            if a.label == AssetLabel.morphology_with_spines
            and not a.is_directory
            and a.status != AssetStatus.uploading
        ),
        None,
    )
    access_found.add(key, (asset,), min(ACCESS_SECONDS, auth.decoded_token.exp - time.time()))
    return asset


def _status_in_cache(epoch: str, asset_id: UUID) -> SpinyMorphologyPackStatus | None:
    directory = pack_dir(epoch, asset_id)
    if info := read_pack_info(directory):
        return SpinyMorphologyPackStatus(
            state=SpinyMorphologyPackState.READY,
            size=info.size,
            sha256=info.sha256,
            parts=info.parts,
        )
    if reason := read_no_pack_reason(directory):
        return SpinyMorphologyPackStatus(state=SpinyMorphologyPackState.REFUSED, reason=reason)
    return None


def _get_or_build_pack(
    morphology_id: UUID,
    asset: Asset | None,
    *,
    user: str,
    access_token: str,
    project_context: ProjectContext,
) -> SpinyMorphologyPackStatus:
    if asset is None:
        return SpinyMorphologyPackStatus(
            state=SpinyMorphologyPackState.REFUSED, reason=NoSpinyMorphologyPackReason.NO_SPINES
        )
    if asset.size > MAX_SOURCE_BYTES:
        return SpinyMorphologyPackStatus(
            state=SpinyMorphologyPackState.REFUSED, reason=NoSpinyMorphologyPackReason.TOO_LARGE
        )

    epoch = ensure_epoch(CacheKind.SPINY_MORPHOLOGY_PACK)
    if status := _status_in_cache(epoch, asset.id):
        return status

    clean_up_abandoned_jobs(BUILD_QUEUES)

    failed = finished = False
    for queue in BUILD_QUEUES:
        job = get_queue(queue).fetch_job(build_job_id(epoch, asset.id, queue))
        if job is None:
            continue
        status = job.get_status(refresh=False)
        if status in LIVE_STATUSES:
            return SpinyMorphologyPackStatus(
                state=SpinyMorphologyPackState.BUILDING, queue_position=job.get_position()
            )
        failed = failed or status == JobStatus.FAILED
        finished = finished or status == JobStatus.FINISHED

    # A build may have finished since the cache was read
    refresh_dirs(pack_dir(epoch, asset.id))
    if status := _status_in_cache(epoch, asset.id):
        return status

    # A failed job is kept for an hour, and only then is the pack built again. A build this user's
    # token was refused the file is not queued again for them for a while, which each poll would.
    if failed or was_refused_build(epoch, asset.id, user):
        return SpinyMorphologyPackStatus(state=SpinyMorphologyPackState.FAILED)

    if finished:
        logger.warning(f"The spiny morphology pack build of {asset.id} finished, but its files are not seen")
    enqueue_build(
        build_queue(asset.size),
        epoch=epoch,
        morphology_id=morphology_id,
        asset_id=asset.id,
        user=user,
        access_token=access_token,
        project_context=project_context,
    )
    return SpinyMorphologyPackStatus(state=SpinyMorphologyPackState.BUILDING)


async def get_spiny_morphology_pack_status(
    morphology_id: UUID, version: int, *, auth: Auth, project_context: ProjectContext
) -> SpinyMorphologyPackStatus:
    """The state of the morphology's spiny morphology pack. A build is queued if the pack is not built yet."""
    if version != SPINY_MORPHOLOGY_PACK_VERSION:
        raise _error(
            f"This server builds spiny morphology packs of version {SPINY_MORPHOLOGY_PACK_VERSION}, not {version}",
            HTTPStatus.CONFLICT,
        )

    def status() -> SpinyMorphologyPackStatus:
        asset = _get_spines_asset(morphology_id, auth=auth, project_context=project_context)
        return _get_or_build_pack(
            morphology_id,
            asset,
            user=auth.decoded_token.sub,
            access_token=auth.access_token,
            project_context=project_context,
        )

    return await run_async(status)


def _pack_response(asset: Asset | None, sha256: str) -> FileResponse:
    not_built = _error("The morphology's spiny morphology pack is not built", HTTPStatus.NOT_FOUND)
    epoch = get_epoch(CacheKind.SPINY_MORPHOLOGY_PACK)
    if asset is None or not epoch:
        raise not_built
    directory = pack_dir(epoch, asset.id)
    info = read_pack_info(directory)
    if info is None:
        refresh_dirs(directory)
        info = read_pack_info(directory)
    if info is None:
        raise not_built
    if info.sha256 != sha256.lower():
        raise _error(
            "The morphology's spiny morphology pack is not the one asked for: ask for its status again",
            HTTPStatus.CONFLICT,
        )
    return FileResponse(
        directory / PACK_FILE_NAME,
        media_type="application/octet-stream",
        # The url names the sha256: its bytes never change
        headers={"ETag": f'"{info.sha256}"', "Cache-Control": "private, max-age=86400, immutable"},
    )


async def get_spiny_morphology_pack(
    morphology_id: UUID, sha256: str, *, auth: Auth, project_context: ProjectContext
) -> FileResponse:
    """The morphology's spiny morphology pack of the given sha256, if it is built. Never queues a build."""

    def response() -> FileResponse:
        asset = _get_spines_asset(morphology_id, auth=auth, project_context=project_context)
        return _pack_response(asset, sha256)

    return await run_async(response)
