import hashlib
import json
from http import HTTPStatus
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

from entitysdk.exception import EntitySDKError
from entitysdk.utils.http import HTTPStatusError
from filelock import FileLock
from rq import SimpleWorker
from rq.job import JobStatus

from app.constants import DIR_LOCK_FILE_NAME, READY_MARKER_FILE_NAME
from app.core.spiny_morphology_pack.build import Pack, build_spiny_morphology_pack_file
from app.core.spiny_morphology_pack.source import (
    InvalidSourceError,
    Repair,
    Repaired,
    SourceTooLargeError,
    UnsupportedFormatError,
)
from app.domains.cell_morphology.spiny_morphology_pack import SPINY_MORPHOLOGY_PACK_VERSION
from app.infrastructure.rq import JobQueue, get_queue
from app.infrastructure.storage.epoch import CacheKind, rotate_epoch
from app.infrastructure.storage.spiny_morphology_pack import (
    MAX_SOURCE_BYTES,
    MAX_SOURCE_DATA_BYTES,
    NO_PACK_FILE_NAME,
    PACK_FILE_NAME,
    PACK_INFO_FILE_NAME,
    SMALL_SOURCE_BYTES,
    SMALL_SOURCE_DATA_BYTES,
    build_job_id,
    build_queue,
    data_limit,
    enqueue_build,
    pack_dir,
    was_refused_build,
)
from app.infrastructure.storage import spiny_morphology_pack as storage
from app.services.worker.cell_morphology import spiny_morphology_pack as service
from tests.core.spiny_morphology_pack.utils import datasets, read_pack, write_h5
from tests.infrastructure.storage.spiny_morphology_pack_case import (
    SpinyMorphologyPackTestCase,
    spines_asset_of,
)


PARTS = {"morphology": [0, 60], "view": [60, 70], "full": [70, 80]}
PACK = Pack(b"pack", PARTS)
USER = "user-sub"


def refused(status: HTTPStatus = HTTPStatus.UNAUTHORIZED) -> EntitySDKError:
    try:
        raise EntitySDKError("refused") from HTTPStatusError(
            str(status.value), request=MagicMock(), response=MagicMock(status_code=status)
        )
    except EntitySDKError as ex:
        return ex


class TestBuildSpinyMorphologyPack(SpinyMorphologyPackTestCase):
    def setUp(self):
        super().setUp()
        self.morphology_id = uuid4()
        self.asset = spines_asset_of()

        patcher = patch.object(service, "_download", side_effect=self.download)
        self.download_file = patcher.start()
        self.addCleanup(patcher.stop)
        self.downloaded_to: list[Path] = []

        patcher = patch.object(service, "build_spiny_morphology_pack_file", return_value=PACK)
        self.build_pack = patcher.start()
        self.addCleanup(patcher.stop)

    def download(self, morphology_id, asset_id, target: Path, **kwargs) -> None:
        self.downloaded_to.append(target)
        target.write_bytes(b"h5")

    def run_build(
        self,
        epoch: str | None = None,
        version: int = SPINY_MORPHOLOGY_PACK_VERSION,
        queue: JobQueue = JobQueue.INTERACTIVE,
    ):
        epoch = epoch or self.epoch()
        service.build_spiny_morphology_pack(
            self.morphology_id,
            self.asset.id,
            version=version,
            epoch=epoch,
            queue=queue,
            job_id=build_job_id(epoch, self.asset.id, queue),
            user=USER,
            access_token="token",
            project_context=self.project_context,
        )

    def directory(self) -> Path:
        return pack_dir(self.epoch(), self.asset.id)

    def test_a_build_writes_the_pack_then_its_info_then_ready(self):
        def check_the_pack_is_there_before(directory, info):
            self.assertEqual((directory / PACK_FILE_NAME).read_bytes(), PACK.data)
            self.assertFalse((directory / READY_MARKER_FILE_NAME).exists())
            write_pack_info(directory, info)

        write_pack_info = service.write_pack_info
        with patch.object(service, "write_pack_info", side_effect=check_the_pack_is_there_before):
            self.run_build()

        directory = self.directory()
        self.assertTrue((directory / READY_MARKER_FILE_NAME).exists())
        self.assertEqual(
            json.loads((directory / PACK_INFO_FILE_NAME).read_text()),
            {
                "size": len(PACK.data),
                "sha256": hashlib.sha256(PACK.data).hexdigest(),
                "parts": PARTS,
            },
        )
        self.assertEqual(list(directory.glob("*.tmp")), [])
        FileLock(directory / DIR_LOCK_FILE_NAME).acquire(timeout=0)

    def test_the_asset_is_downloaded_with_the_user_token_to_local_disk_and_removed(self):
        for queue, limit, data in [
            (JobQueue.INTERACTIVE, SMALL_SOURCE_BYTES, SMALL_SOURCE_DATA_BYTES),
            (JobQueue.ONDEMAND, MAX_SOURCE_BYTES, MAX_SOURCE_DATA_BYTES),
        ]:
            with self.subTest(queue=queue):
                self.downloaded_to.clear()

                self.run_build(queue=queue)

                args, kwargs = self.download_file.call_args
                self.assertEqual(args[:2], (self.morphology_id, self.asset.id))
                self.assertEqual(kwargs["access_token"], "token")
                self.assertEqual(kwargs["project_context"], self.project_context)
                self.assertEqual(kwargs["limit"], limit)
                (target,) = self.downloaded_to
                # Its own name, never the asset's path
                self.assertEqual(target.name, service.SOURCE_FILE_NAME)
                self.assertTrue(target.is_relative_to(Path(tempfile.gettempdir())))
                self.assertFalse(target.is_relative_to(self.storage))
                self.assertFalse(target.parent.exists())
                self.assertEqual(self.build_pack.call_args.args, (target,))
                self.assertEqual(self.build_pack.call_args.kwargs, {"max_bytes": data})
                (self.directory() / READY_MARKER_FILE_NAME).unlink()

    def test_the_download_is_removed_after_a_failure(self):
        self.build_pack.side_effect = RuntimeError("killed")

        with self.assertRaises(RuntimeError):
            self.run_build()

        (target,) = self.downloaded_to
        self.assertFalse(target.parent.exists())
        self.assertFalse((self.directory() / READY_MARKER_FILE_NAME).exists())

    def test_an_invalid_file(self):
        self.build_pack.side_effect = InvalidSourceError("The file holds 2 neurons, not one")

        self.run_build()

        marker = json.loads((self.directory() / NO_PACK_FILE_NAME).read_text())
        self.assertEqual(
            marker, {"reason": "invalid_file", "details": "The file holds 2 neurons, not one"}
        )
        self.assertFalse((self.directory() / READY_MARKER_FILE_NAME).exists())
        self.assertFalse((self.directory() / PACK_FILE_NAME).exists())
        (target,) = self.downloaded_to
        self.assertFalse(target.parent.exists())

    def test_the_legacy_layout_is_refused_as_unsupported_and_logged(self):
        self.build_pack.side_effect = UnsupportedFormatError("The spine table has no spine types")

        with patch.object(service.logger, "warning") as warning:
            self.run_build()

        marker = json.loads((self.directory() / NO_PACK_FILE_NAME).read_text())
        self.assertEqual(
            marker,
            {"reason": "unsupported_format", "details": "The spine table has no spine types"},
        )
        self.assertIn("no spine types", warning.call_args.args[0])

    def test_a_pack_built_around_faults_is_logged_as_a_warning(self):
        self.build_pack.return_value = Pack(
            b"pack", PARTS, (Repaired(Repair.NON_FINITE_VERTICES, spines=35, count=51),)
        )

        with patch.object(service.logger, "warning") as warning:
            self.run_build()

        self.assertTrue((self.directory() / READY_MARKER_FILE_NAME).exists())
        message = warning.call_args.args[0]
        self.assertIn(str(self.morphology_id), message)
        self.assertIn("51 non-finite vertices, in 35 spines", message)

    def test_a_pack_built_without_faults_logs_no_warning(self):
        epoch = self.epoch()

        with patch.object(service.logger, "warning") as warning:
            self.run_build(epoch)

        warning.assert_not_called()

    def test_too_large_on_the_large_queue_is_refused(self):
        for error in [
            service._OverLimitError("The file holds more than 2 bytes"),
            SourceTooLargeError("`/points` takes 3 bytes"),
        ]:
            with self.subTest(error=type(error).__name__):
                self.build_pack.side_effect = error

                self.run_build(queue=JobQueue.ONDEMAND)

                marker = json.loads((self.directory() / NO_PACK_FILE_NAME).read_text())
                self.assertEqual(marker, {"reason": "too_large", "details": str(error)})
                self.assertEqual(self.queued_ids(JobQueue.ONDEMAND), [])
                (self.directory() / NO_PACK_FILE_NAME).unlink()

    def check_moved_to_the_large_queue(self):
        lock_held = []

        def enqueue(*args, **kwargs):
            lock = FileLock(self.directory() / DIR_LOCK_FILE_NAME)
            lock.acquire(timeout=0)
            lock.release()
            lock_held.append(False)
            return enqueue_build(*args, **kwargs)

        with patch.object(service, "enqueue_build", side_effect=enqueue):
            self.run_build(queue=JobQueue.INTERACTIVE)

        self.assertEqual(lock_held, [False])
        self.assertFalse((self.directory() / NO_PACK_FILE_NAME).exists())
        job_id = build_job_id(self.epoch(), self.asset.id, JobQueue.ONDEMAND)
        self.assertEqual(self.queued_ids(JobQueue.ONDEMAND), [job_id])
        job = get_queue(JobQueue.ONDEMAND).fetch_job(job_id)
        assert job is not None
        self.assertEqual(job.kwargs["queue"], JobQueue.ONDEMAND.value)
        self.assertEqual(job.kwargs["user"], USER)
        self.assertEqual(job.kwargs["access_token"], "token")

    def test_a_download_over_the_limit_on_low_is_moved_to_the_large_queue(self):
        self.download_file.side_effect = service._OverLimitError("more than 300 MiB")

        self.check_moved_to_the_large_queue()

        self.build_pack.assert_not_called()

    def test_data_over_the_budget_on_low_is_moved_to_the_large_queue(self):
        self.build_pack.side_effect = SourceTooLargeError("`/points` takes 3 bytes")

        self.check_moved_to_the_large_queue()

    def check_refused(self, status: HTTPStatus):
        self.download_file.side_effect = refused(status)

        self.run_build()

        self.build_pack.assert_not_called()
        self.assertEqual(list(self.directory().iterdir()), [])
        self.assertTrue(was_refused_build(self.epoch(), self.asset.id, USER))
        self.assertFalse(was_refused_build(self.epoch(), self.asset.id, "another"))
        self.assertEqual(self.queued_ids(JobQueue.INTERACTIVE), [])

    def test_a_download_refused_for_an_expired_token_is_noted_for_the_user(self):
        self.check_refused(HTTPStatus.UNAUTHORIZED)

    def test_a_download_forbidden_is_noted_for_the_user(self):
        self.check_refused(HTTPStatus.FORBIDDEN)

    def test_another_download_error_fails_the_job(self):
        self.download_file.side_effect = refused(HTTPStatus.INTERNAL_SERVER_ERROR)

        with self.assertRaises(EntitySDKError):
            self.run_build()

        self.assertFalse(was_refused_build(self.epoch(), self.asset.id, USER))

    def test_nothing_is_done_once_settled(self):
        for marker in [READY_MARKER_FILE_NAME, NO_PACK_FILE_NAME]:
            with self.subTest(marker=marker):
                directory = self.directory()
                directory.mkdir(parents=True, exist_ok=True)
                (directory / marker).touch()

                self.run_build()

                self.build_pack.assert_not_called()
                self.download_file.assert_not_called()
                (directory / marker).unlink()

    def test_nothing_is_done_while_another_build_holds_the_lock(self):
        directory = self.directory()
        directory.mkdir(parents=True)
        holder = FileLock(directory / DIR_LOCK_FILE_NAME)
        holder.acquire()
        self.addCleanup(holder.release)

        self.run_build()

        self.build_pack.assert_not_called()
        self.download_file.assert_not_called()

    def test_nothing_is_done_for_a_job_of_another_version(self):
        self.run_build(version=SPINY_MORPHOLOGY_PACK_VERSION + 1)

        self.build_pack.assert_not_called()
        self.assertEqual(list(self.storage.iterdir()), [])

    def test_nothing_is_done_in_a_cache_cleared_since(self):
        epoch = self.epoch()
        rotate_epoch(CacheKind.SPINY_MORPHOLOGY_PACK)

        self.run_build(epoch=epoch)

        self.build_pack.assert_not_called()
        self.assertEqual(list(self.storage.iterdir()), [])

    def test_a_real_build_records_the_parts_of_its_index(self):
        def download(morphology_id, asset_id, target, **kwargs) -> None:
            write_h5(target, datasets())

        self.download_file.side_effect = download
        self.build_pack.side_effect = build_spiny_morphology_pack_file

        self.run_build()

        pack = (self.directory() / PACK_FILE_NAME).read_bytes()
        info = json.loads((self.directory() / PACK_INFO_FILE_NAME).read_text())
        self.assertEqual(info["parts"], read_pack(pack).index["parts"])
        self.assertEqual(info["size"], len(pack))
        self.assertEqual(info["parts"]["full"][1], len(pack))


class TestLimits(SpinyMorphologyPackTestCase):
    def test_the_measured_sample_is_built_on_low(self):
        # 864691135309722950-with-spines.h5: gzip-compressed, 282.4 MB on disk, read into 486.7 MB
        file_bytes, data_bytes = 282_400_000, 486_700_000

        self.assertEqual(build_queue(file_bytes), JobQueue.INTERACTIVE)
        self.assertGreater(data_limit(JobQueue.INTERACTIVE), data_bytes)

    def test_a_file_at_the_limit_holding_as_much_data_as_the_sample_is_built(self):
        ratio = 486.7 / 282.4

        self.assertGreater(data_limit(JobQueue.INTERACTIVE), SMALL_SOURCE_BYTES * ratio)
        self.assertGreater(data_limit(JobQueue.ONDEMAND), MAX_SOURCE_BYTES * ratio)


class TestDownload(SpinyMorphologyPackTestCase):
    def setUp(self):
        super().setUp()
        self.morphology_id = uuid4()
        self.asset_id = uuid4()
        self.target = Path(tempfile.mkdtemp()) / service.SOURCE_FILE_NAME
        self.addCleanup(lambda: self.target.unlink(missing_ok=True))
        self.closed: list[bool] = []

    def stream(self, chunks):
        def stream_response(**kwargs):
            self.request = kwargs
            try:
                yield from chunks
            finally:
                self.closed.append(True)

        return patch.object(service, "stream_response", side_effect=stream_response)

    def download(self, limit: int):
        service._download(
            self.morphology_id,
            self.asset_id,
            self.target,
            limit=limit,
            access_token="token",
            project_context=self.project_context,
        )

    def test_writes_the_file_with_the_user_token(self):
        with self.stream([b"ab", b"cd"]):
            self.download(limit=4)

        self.assertEqual(self.target.read_bytes(), b"abcd")
        self.assertTrue(
            self.request["url"].endswith(
                f"/cell-morphology/{self.morphology_id}/assets/{self.asset_id}/download"
            )
        )
        self.assertEqual(self.request["method"], "GET")
        self.assertEqual(self.request["headers"]["Authorization"], "Bearer token")
        self.assertEqual(
            self.request["headers"]["project-id"], str(self.project_context.project_id)
        )
        self.assertEqual(self.closed, [True])

    def test_stops_past_the_limit_and_closes_the_response(self):
        def endless():
            while True:
                yield b"x" * 3

        with (
            self.stream(endless()),
            self.assertRaisesRegex(service._OverLimitError, "more than 7 bytes"),
        ):
            self.download(limit=7)

        self.assertEqual(self.target.stat().st_size, 6)
        self.assertEqual(self.closed, [True])


class TestFailedBuildInTheWorker(SpinyMorphologyPackTestCase):
    def test_a_failure_frees_the_lock_and_the_job_is_retried_once(self):
        asset = spines_asset_of()
        epoch = self.epoch()
        job = enqueue_build(
            JobQueue.INTERACTIVE,
            epoch=epoch,
            morphology_id=uuid4(),
            asset_id=asset.id,
            user=USER,
            access_token="token",
            project_context=self.project_context,
        )
        assert job is not None
        directory = pack_dir(epoch, asset.id)

        def fail(morphology_id, asset_id, directory, *, job_id, **kwargs):
            (directory / f"{PACK_FILE_NAME}.{job_id}.tmp").write_bytes(b"part")
            raise RuntimeError("the build failed")

        with patch.object(service, "_build", side_effect=fail) as build:
            # A burst worker runs the retry too
            SimpleWorker([get_queue(JobQueue.INTERACTIVE)], connection=self.redis).work(burst=True)

        self.assertEqual(build.call_count, 2)
        self.assertEqual(build.call_args.kwargs["queue"], JobQueue.INTERACTIVE)
        job = get_queue(JobQueue.INTERACTIVE).fetch_job(job.id)
        assert job is not None
        self.assertEqual(job.get_status(), JobStatus.FAILED)
        self.assertEqual(job.retries_left, 0)
        self.assertEqual(list(directory.iterdir()), [])

    def test_a_failure_cleans_up_the_directory_of_the_jobs_version(self):
        epoch = self.epoch()
        asset_id = spines_asset_of().id
        version = SPINY_MORPHOLOGY_PACK_VERSION + 1
        directory = pack_dir(epoch, asset_id, version)
        directory.mkdir(parents=True)
        (directory / DIR_LOCK_FILE_NAME).touch()
        (directory / f"{PACK_FILE_NAME}.job.tmp").write_bytes(b"part")
        job = SimpleNamespace(
            id="job", kwargs={"epoch": epoch, "asset_id": asset_id, "version": version}
        )

        storage.remove_build_leftovers(job, None, RuntimeError, RuntimeError("failed"), None)  # type: ignore[arg-type]

        self.assertEqual(list(directory.iterdir()), [])
