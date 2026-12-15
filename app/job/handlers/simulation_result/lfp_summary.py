from uuid import UUID

from app.domains.simulation_result.lfp_summary import GroupsUnavailable
from app.infrastructure.rq import JobQueue, get_current_job_id
from app.infrastructure.storage.build_outcome import BuildOutcome
from app.infrastructure.storage.lfp_summary import read_outcome, summary_dir
from app.services.worker.simulation_result.lfp_summary import build_lfp_summary


def build(
    *,
    asset_id: UUID,
    epoch: str,
    queue: str,
    url: str,
    size: int,
    nodes: dict[str, str],
    groups_unavailable: GroupsUnavailable | None = None,
    regroup: bool = False,
) -> BuildOutcome | None:
    build_lfp_summary(
        asset_id,
        epoch=epoch,
        queue=JobQueue(queue),
        job_id=get_current_job_id(),
        url=url,
        size=size,
        nodes=nodes,
        groups_unavailable=groups_unavailable,
        regroup=regroup,
    )
    return read_outcome(summary_dir(epoch, asset_id))
