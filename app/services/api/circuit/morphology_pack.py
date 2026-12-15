from functools import partial
from http import HTTPStatus
from uuid import UUID

from entitysdk.common import ProjectContext
from entitysdk.models import Circuit
from entitysdk.types import CircuitScale
from fastapi.responses import FileResponse

from app.core.exceptions import AppError
from app.domains.circuit.morphology_pack import (
    MorphologyPackState,
    MorphologyPackStatus,
    NoPackReason,
)
from app.infrastructure.kc.auth import Auth
from app.infrastructure.rq import JobQueue, clean_up_abandoned_jobs
from app.infrastructure.storage.build_outcome import (
    BuildOutcome,
    Builds,
    find_builds,
    info_of,
    reason_of,
    unseen,
)
from app.infrastructure.storage.epoch import CacheKind, ensure_epoch, get_epoch
from app.infrastructure.storage.morphology_pack import (
    BUILD_QUEUES,
    MAX_NEURONS,
    PACK_FILE_NAME,
    SMALL_BUILD_MAX_NEURONS,
    PackInfo,
    build_job_id,
    enqueue_build,
    pack_dir,
    read_outcome,
    read_pack_info,
)
from app.services.api.entitycore import get_entity_or_not_found, user_client
from app.utils.asyncio import run_async


def _get_circuit(circuit_id: UUID, *, auth: Auth, project_context: ProjectContext) -> Circuit:
    """The circuit, as the user may see it. The cache is shared by everyone, so it is only read
    for a circuit the user has access to.
    """
    return get_entity_or_not_found(
        user_client(auth.access_token, project_context),
        circuit_id,
        Circuit,
        message="Circuit not found",
    )


def _status_of(outcome: BuildOutcome | None) -> MorphologyPackStatus | None:
    if info := info_of(outcome, PackInfo):
        return MorphologyPackStatus(
            state=MorphologyPackState.READY, size=info.size, sha256=info.sha256
        )
    if reason := reason_of(outcome, NoPackReason):
        return MorphologyPackStatus(state=MorphologyPackState.REFUSED, reason=reason)
    return None


def _status_in_cache(epoch: str, circuit_id: UUID) -> MorphologyPackStatus | None:
    return _status_of(read_outcome(pack_dir(epoch, circuit_id)))


def _seen(epoch: str, circuit_id: UUID) -> bool:
    return (pack_dir(epoch, circuit_id) / PACK_FILE_NAME).exists()


def _builds(epoch: str, circuit_id: UUID) -> Builds:
    return find_builds(BUILD_QUEUES, partial(build_job_id, epoch, circuit_id))


def _get_or_build_pack(
    circuit: Circuit, *, access_token: str, project_context: ProjectContext
) -> MorphologyPackStatus:
    if circuit.scale == CircuitScale.single:
        return MorphologyPackStatus(
            state=MorphologyPackState.REFUSED, reason=NoPackReason.SINGLE_NEURON
        )
    if circuit.number_neurons > MAX_NEURONS:
        return MorphologyPackStatus(
            state=MorphologyPackState.REFUSED, reason=NoPackReason.TOO_LARGE
        )

    assert circuit.id is not None
    epoch = ensure_epoch(CacheKind.MORPHOLOGY_PACK)
    if status := _status_in_cache(epoch, circuit.id):
        return status

    clean_up_abandoned_jobs(BUILD_QUEUES)

    builds = _builds(epoch, circuit.id)
    if builds.live:
        return MorphologyPackStatus(
            state=MorphologyPackState.BUILDING, queue_position=builds.live.get_position()
        )

    # A build may have finished since the cache was read
    if status := _status_in_cache(epoch, circuit.id):
        return status
    if unseen(builds.outcome, PackInfo, lambda _: _seen(epoch, circuit.id)):
        return MorphologyPackStatus(state=MorphologyPackState.BUILDING)
    if status := _status_of(builds.outcome):
        return status

    # A failed job is kept for a day, and only then is the circuit built again
    if builds.failed:
        return MorphologyPackStatus(state=MorphologyPackState.FAILED)

    enqueue_build(
        JobQueue.LOW if circuit.number_neurons <= SMALL_BUILD_MAX_NEURONS else JobQueue.CPU4_MEM16,
        epoch=epoch,
        circuit_id=circuit.id,
        access_token=access_token,
        project_context=project_context,
    )
    return MorphologyPackStatus(state=MorphologyPackState.BUILDING)


async def get_morphology_pack_status(
    circuit_id: UUID, *, auth: Auth, project_context: ProjectContext
) -> MorphologyPackStatus:
    """The state of the circuit's pack. A build is queued if the pack is not built yet."""
    circuit = await run_async(
        lambda: _get_circuit(circuit_id, auth=auth, project_context=project_context)
    )
    return await run_async(
        lambda: _get_or_build_pack(
            circuit, access_token=auth.access_token, project_context=project_context
        )
    )


def _pack_response(circuit_id: UUID) -> FileResponse:
    not_built = AppError(
        message="The circuit's morphology pack is not built",
        error_code=None,
        http_status_code=HTTPStatus.NOT_FOUND,
    )
    epoch = get_epoch(CacheKind.MORPHOLOGY_PACK)
    if not epoch:
        raise not_built
    directory = pack_dir(epoch, circuit_id)
    info = read_pack_info(directory)
    if info is None and _seen(epoch, circuit_id):
        # Built moments ago, its info not seen here yet but its job says what it is
        info = info_of(_builds(epoch, circuit_id).outcome, PackInfo)
    if info is None:
        raise not_built
    return FileResponse(
        directory / PACK_FILE_NAME,
        media_type="application/octet-stream",
        headers={"ETag": f'"{info.sha256}"'},
    )


async def get_morphology_pack(
    circuit_id: UUID, *, auth: Auth, project_context: ProjectContext
) -> FileResponse:
    """The circuit's pack, if it is built. Never queues a build."""
    await run_async(lambda: _get_circuit(circuit_id, auth=auth, project_context=project_context))
    return await run_async(lambda: _pack_response(circuit_id))
