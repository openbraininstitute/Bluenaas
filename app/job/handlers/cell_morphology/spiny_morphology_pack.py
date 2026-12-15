from uuid import UUID

from entitysdk.common import ProjectContext

from app.infrastructure.rq import JobQueue, get_current_job_id
from app.infrastructure.storage.build_outcome import BuildOutcome
from app.infrastructure.storage.spiny_morphology_pack import pack_dir, read_outcome
from app.services.worker.cell_morphology.spiny_morphology_pack import build_spiny_morphology_pack


def build(
    *,
    morphology_id: UUID,
    asset_id: UUID,
    epoch: str,
    version: int,
    queue: str,
    user: str,
    access_token: str,
    project_context: ProjectContext,
) -> BuildOutcome | None:
    build_spiny_morphology_pack(
        morphology_id,
        asset_id,
        version=version,
        epoch=epoch,
        queue=JobQueue(queue),
        job_id=get_current_job_id(),
        user=user,
        access_token=access_token,
        project_context=project_context,
    )
    return read_outcome(pack_dir(epoch, asset_id))
