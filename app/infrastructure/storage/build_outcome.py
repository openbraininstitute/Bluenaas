"""What a cache build settled, as its RQ job returns it, for the API to read without the files.

The API reads the cache on EFS, which another container writes. The NFS client keeps "not there"
answers for a while, so the API can miss a build's files for up to a minute after the job is over.
A build job returns what it settled, as the files say, and the API takes that from the job until it
sees the files.

An outcome is `{"info": {...}}` for something built, its info as written next to it, or
`{"reason": "..."}` for something refused. Plain values, so a job queued by one release is read by
the next.
"""

import json
from dataclasses import asdict
from enum import StrEnum
from functools import cached_property
from pathlib import Path
from typing import Any, Callable, Iterable, TypeVar

from rq.job import Job, JobStatus

from app.infrastructure.redis import redis_client
from app.infrastructure.rq import JobQueue

BuildOutcome = dict[str, Any]

LIVE_STATUSES = frozenset(
    {JobStatus.QUEUED, JobStatus.SCHEDULED, JobStatus.STARTED, JobStatus.DEFERRED}
)

# How long a finished build's outcome is kept: well past the time the files take to be seen
BUILD_RESULT_TTL = 15 * 60

Info = TypeVar("Info")
Reason = TypeVar("Reason", bound=StrEnum)


def built(info: Any) -> BuildOutcome:
    # As the info file holds it: enum members become their values
    return {"info": json.loads(json.dumps(asdict(info)))}


def refused(reason: StrEnum) -> BuildOutcome:
    return {"reason": reason.value}


def outcome_in_files(
    directory: Path,
    read_info: Callable[[Path], Any | None],
    read_reason: Callable[[Path], StrEnum | None],
) -> BuildOutcome | None:
    """What the files say was settled, None if nothing is yet."""
    if info := read_info(directory):
        return built(info)
    if reason := read_reason(directory):
        return refused(reason)
    return None


def info_of(outcome: BuildOutcome | None, info_type: type[Info]) -> Info | None:
    """The info built, None where the outcome holds none, or holds one of another format."""
    if outcome is None or "info" not in outcome:
        return None
    try:
        return info_type(**outcome["info"])
    except TypeError:
        return None


def reason_of(outcome: BuildOutcome | None, reason_type: type[Reason]) -> Reason | None:
    """The reason refused, None where the outcome holds none, or one this release doesn't know."""
    if outcome is None or "reason" not in outcome:
        return None
    try:
        return reason_type(outcome["reason"])
    except ValueError:
        return None


def unseen(
    outcome: BuildOutcome | None, info_type: type[Info], seen: Callable[[Info], bool]
) -> bool:
    """Built, its files not seen here yet: ready once they are, and not to be queued again."""
    info = info_of(outcome, info_type)
    return info is not None and not seen(info)


class Builds:
    """The build jobs of one cache entry, one a queue at most."""

    def __init__(self, jobs: Iterable[Job | None]):
        found = [(job, job.get_status(refresh=False)) for job in jobs if job is not None]
        # Queued or running
        self.live = next((job for job, status in found if status in LIVE_STATUSES), None)
        self.failed = any(status == JobStatus.FAILED for _, status in found)
        self._finished = [job for job, status in found if status == JobStatus.FINISHED]

    @cached_property
    def outcome(self) -> BuildOutcome | None:
        """What the first finished one settled."""
        values = (job.return_value() for job in self._finished)
        return next((value for value in values if isinstance(value, dict)), None)


def find_builds(queues: Iterable[JobQueue], job_id: Callable[[JobQueue], str]) -> Builds:
    return Builds(Job.fetch_many([job_id(queue) for queue in queues], connection=redis_client))
