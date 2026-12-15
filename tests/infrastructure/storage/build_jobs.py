from typing import Any

from rq.job import Job, JobStatus
from rq.results import Result

from app.infrastructure.rq import JobQueue, get_queue


def finish(job: Job, value: Any = None) -> None:
    """Make the job look run to its end by a worker, which it returned `value` from."""
    get_queue(JobQueue(job.origin)).remove(job)
    job.set_status(JobStatus.FINISHED)
    Result.create(job, Result.Type.SUCCESSFUL, ttl=500, return_value=value)
