import hashlib
import json
import os
import time
from pathlib import Path
from uuid import UUID

import numpy as np
from filelock import FileLock, Timeout
from loguru import logger

from app.config.settings import settings
from app.constants import DIR_LOCK_FILE_NAME, READY_MARKER_FILE_NAME
from app.core.lfp_summary.nodes import cell_labels
from app.core.lfp_summary.ranges import HttpRanges, NoSuchFileError, url_expires_at
from app.core.lfp_summary.summary import (
    READS_IN_FLIGHT,
    CellLabels,
    NotSummarisableError,
    OverMemoryError,
    duration,
    sum_report,
    verify,
    write_summary,
)
from app.domains.simulation_result.lfp_summary import GroupsUnavailable, NoSummaryReason
from app.infrastructure.rq import JobQueue
from app.infrastructure.storage import write_atomically
from app.infrastructure.storage.epoch import CacheKind, current_epoch
from app.utils.memory import memory_limit, peak_held
from app.infrastructure.storage.lfp_summary import (
    FORMAT_VERSION,
    INDEX_FILE_NAME,
    NO_SUMMARY_FILE_NAME,
    READ_BYTES_PER_SECOND,
    SUMMARY_FILE_NAME,
    SummaryInfo,
    build_job_id,
    enqueue_build,
    read_summary_info,
    summary_dir,
    write_no_summary,
    write_summary_info,
)

# What a URL must have left besides the time its report takes to read
URL_MARGIN_SECONDS = 60


def _is_settled(directory: Path) -> bool:
    return (directory / READY_MARKER_FILE_NAME).exists() or (
        directory / NO_SUMMARY_FILE_NAME
    ).exists()


def _to_build(directory: Path, regroup: bool) -> bool:
    """Whether the summary is still to be built, or, to `regroup`, is built without its groups."""
    if not regroup:
        return not _is_settled(directory)
    info = read_summary_info(directory)
    return info is not None and info.groups_unavailable is not None


def _labels_from(nodes: dict[str, str]) -> CellLabels:
    """A population's cells' labels from its nodes file. None if it isn't there or is no nodes file:
    the report is still summarised, and without its groups. A read that fails raises, for the build
    to be tried again, as a summary without groups would stay in the cache. It comes before the
    report is read, so it costs little.
    """

    def labels_of(population: str, node_ids: np.ndarray) -> dict[str, np.ndarray]:
        url = nodes.get(population)
        if url is None:
            return {}
        try:
            with HttpRanges(url, connections=READS_IN_FLIGHT) as ranges:
                return cell_labels(ranges.read, ranges.size(), population, node_ids)
        except (OSError, ValueError, IndexError, NoSuchFileError) as ex:
            # Its type alone: the message of some of these holds the URL's signature
            logger.warning(f"The nodes of {population} can't be read: {type(ex).__name__}")
            return {}

    return labels_of


def _build(
    asset_id: UUID,
    directory: Path,
    *,
    queue: JobQueue,
    job_id: str,
    url: str,
    size: int,
    nodes: dict[str, str],
    groups_unavailable: GroupsUnavailable | None,
) -> bool:
    """Build the summary, or leave the reason there is none. Returns whether it takes more memory
    than this queue's share but maybe not a larger one's.
    """
    with HttpRanges(url, connections=READS_IN_FLIGHT) as ranges:
        try:
            report = sum_report(
                ranges.read,
                size,
                labels_of=_labels_from(nodes),
                label=str(asset_id),
                memory=memory_limit() // settings.NUM_WORKERS,
                move_for_groups=queue == JobQueue.INTERACTIVE,
            )
        except NotSummarisableError as ex:
            logger.info(f"The LFP report {asset_id} is not summarised: {ex}")
            write_no_summary(directory, ex.reason, str(ex))
            return False
        except OverMemoryError as ex:
            if queue == JobQueue.INTERACTIVE:
                logger.info(f"The LFP summary of {asset_id} is too large for {queue.value}: {ex}")
                return True
            write_no_summary(directory, NoSummaryReason.TOO_LARGE, str(ex))
            return False

    tmp = directory / f"{SUMMARY_FILE_NAME}.{job_id}.tmp"
    write_started = time.monotonic()
    index = write_summary(
        report,
        tmp,
        version=FORMAT_VERSION,
        source={"asset_id": str(asset_id), "size": size},
        # Not where the report itself can't have groups
        groups_unavailable=groups_unavailable if report.groupable else None,
    )
    verify_started = time.monotonic()
    verify(tmp, index)
    verified = time.monotonic()
    index_text = json.dumps(index)
    with tmp.open("rb") as f:
        digest = hashlib.file_digest(f, "sha256")
    # Of the index too, the ETag of both: a regroup that finds no groups writes the same h5
    digest.update(index_text.encode())
    sha256 = digest.hexdigest()
    summary_size = tmp.stat().st_size
    info = SummaryInfo(
        size=summary_size,
        sha256=sha256,
        groups_unavailable=index["groups_unavailable"],
    )
    replaced = read_summary_info(directory)
    os.replace(tmp, info.path(directory, SUMMARY_FILE_NAME))
    write_atomically(info.path(directory, INDEX_FILE_NAME), index_text)
    # What makes it current, in place of any summary it replaces
    write_summary_info(directory, info)
    (directory / READY_MARKER_FILE_NAME).touch()
    if replaced is not None and replaced.sha256[:16] != sha256[:16]:
        # A reader of it is answered 412 and reads this one; one reading it now has it open
        for name in (SUMMARY_FILE_NAME, INDEX_FILE_NAME):
            replaced.path(directory, name).unlink(missing_ok=True)
    logger.info(
        f"LFP summary of {asset_id} built, {summary_size} bytes: written in"
        f" {duration(verify_started - write_started)}, verified in"
        f" {duration(verified - verify_started)}, {peak_held() / 2**30:.1f} GiB of memory at most"
    )
    return False


def build_lfp_summary(
    asset_id: UUID,
    *,
    epoch: str,
    queue: JobQueue,
    job_id: str,
    url: str,
    size: int,
    nodes: dict[str, str],
    groups_unavailable: GroupsUnavailable | None = None,
    regroup: bool = False,
) -> None:
    """Build the report's summary into the cache, unless it is there or another build holds it. To
    `regroup`, build it again where it is there without its groups, which `nodes` now give.

    A build on `INTERACTIVE` that would go over its worker's share of the memory is moved to
    `ONDEMAND`.
    """
    if current_epoch(CacheKind.LFP_SUMMARY) != epoch:
        # The next request for the summary queues it in the new epoch
        logger.info("The LFP summary cache was cleared since the build was queued")
        return
    if job_id != build_job_id(epoch, asset_id, queue, regroup=regroup):
        # Queued for another format, before a deploy: its leftovers would be looked for there, and
        # the next request queues it for this one
        logger.info(f"The LFP summary build {job_id} is for another format than {FORMAT_VERSION}")
        return

    directory = summary_dir(epoch, asset_id)
    directory.mkdir(parents=True, exist_ok=True)
    if not _to_build(directory, regroup):
        return

    expires_at = url_expires_at(url)
    needed = URL_MARGIN_SECONDS + size / READ_BYTES_PER_SECOND
    if expires_at is not None and (left := expires_at - time.time()) < needed:
        # Finished, not failed: the next request for the summary queues it with a new URL. A URL too
        # short even when new would repeat this on every poll, so it is a warning.
        logger.warning(
            f"The URL of the LFP report {asset_id} has {left:.0f} s left, its read needs {needed:.0f} s"
        )
        return

    # Not waiting: the one holding the lock builds the same summary
    lock = FileLock(directory / DIR_LOCK_FILE_NAME)
    try:
        lock.acquire(timeout=0)
    except Timeout:
        logger.info(f"Another job is building the LFP summary of {asset_id}")
        return

    try:
        too_large = _to_build(directory, regroup) and _build(
            asset_id,
            directory,
            queue=queue,
            job_id=job_id,
            url=url,
            size=size,
            nodes=nodes,
            groups_unavailable=groups_unavailable,
        )
    finally:
        lock.release()

    if too_large:
        # Queued once the lock is free, so the larger build doesn't find it held
        enqueue_build(
            JobQueue.ONDEMAND,
            epoch=epoch,
            asset_id=asset_id,
            url=url,
            size=size,
            nodes=nodes,
            groups_unavailable=groups_unavailable,
            regroup=regroup,
        )
