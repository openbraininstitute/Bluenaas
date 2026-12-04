import hashlib
import json
from http import HTTPStatus
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

from entitysdk.exception import EntitySDKError
from entitysdk.models import CellMorphology
from entitysdk.utils.http import HTTPStatusError
from filelock import FileLock
from rq import SimpleWorker
from rq.job import JobStatus

from app.constants import DIR_LOCK_FILE_NAME, READY_MARKER_FILE_NAME
from app.core.spiny_morphology_pack.build import Pack, build_spiny_morphology_pack_file
from app.core.spiny_morphology_pack.source import InvalidSourceError
from app.domains.cell_morphology.spiny_morphology_pack import SPINY_MORPHOLOGY_PACK_VERSION
from app.infrastructure.rq import JobQueue, get_queue
from app.infrastructure.storage.epoch import CacheKind, rotate_epoch
from app.infrastructure.storage.spiny_morphology_pack import (
    NO_PACK_FILE_NAME,
    PACK_FILE_NAME,
    PACK_INFO_FILE_NAME,
    build_job_id,
    enqueue_build,
    pack_dir,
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


class TestBuildSpinyMorphologyPack(SpinyMorphologyPackTestCase):
    def setUp(self):
        super().setUp()
        self.morphology_id = uuid4()
        self.asset = spines_asset_of()

        patcher = patch.object(service, "Client")
        self.client = patcher.start().return_value
        self.addCleanup(patcher.stop)
        self.downloaded_into: list[Path] = []
        self.client.download_file.side_effect = self.download

        patcher = patch.object(service, "build_spiny_morphology_pack_file", return_value=PACK)
        self.build_pack = patcher.start()
        self.addCleanup(patcher.stop)

    def download(self, *, entity_id, entity_type, asset_id, output_path) -> Path:
        self.downloaded_into.append(output_path)
        path = output_path / "spines.h5"
        path.write_bytes(b"h5")
        return path

    def run_build(self, epoch: str | None = None, version: int = SPINY_MORPHOLOGY_PACK_VERSION):
        epoch = epoch or self.epoch()
        service.build_spiny_morphology_pack(
            self.morphology_id,
            self.asset.id,
            version=version,
            epoch=epoch,
            job_id=build_job_id(epoch, self.asset.id, JobQueue.LOW),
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
        with patch.object(service, "Client") as client_class:
            client_class.return_value.download_file.side_effect = self.download

            self.run_build()

        self.assertEqual(client_class.call_args.kwargs["token_manager"], "token")
        self.assertEqual(client_class.call_args.kwargs["project_context"], self.project_context)
        kwargs = client_class.return_value.download_file.call_args.kwargs
        self.assertEqual(
            (kwargs["entity_id"], kwargs["entity_type"], kwargs["asset_id"]),
            (self.morphology_id, CellMorphology, self.asset.id),
        )
        (staged,) = self.downloaded_into
        self.assertTrue(staged.is_relative_to(Path(tempfile.gettempdir())))
        self.assertFalse(staged.is_relative_to(self.storage))
        self.assertFalse(staged.exists())
        self.assertEqual(self.build_pack.call_args.args[0], staged / "spines.h5")

    def test_the_download_is_removed_after_a_failure(self):
        self.build_pack.side_effect = RuntimeError("killed")

        with self.assertRaises(RuntimeError):
            self.run_build()

        (staged,) = self.downloaded_into
        self.assertFalse(staged.exists())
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
        (staged,) = self.downloaded_into
        self.assertFalse(staged.exists())

    def test_a_file_larger_than_it_was_declared(self):
        with patch.object(service, "MAX_SOURCE_BYTES", 1):
            self.run_build()

        marker = json.loads((self.directory() / NO_PACK_FILE_NAME).read_text())
        self.assertEqual(marker, {"reason": "too_large", "details": "The file holds 2 bytes"})
        self.build_pack.assert_not_called()

    def test_a_download_refused_leaves_nothing_for_the_next_request_to_queue_it_again(self):
        def refuse(**kwargs):
            response = MagicMock(status_code=HTTPStatus.UNAUTHORIZED)
            raise EntitySDKError("refused") from HTTPStatusError(
                "401", request=MagicMock(), response=response
            )

        self.client.download_file.side_effect = refuse

        self.run_build()

        self.build_pack.assert_not_called()
        self.assertEqual(list(self.directory().iterdir()), [])

    def test_nothing_is_done_once_settled(self):
        for marker in [READY_MARKER_FILE_NAME, NO_PACK_FILE_NAME]:
            with self.subTest(marker=marker):
                directory = self.directory()
                directory.mkdir(parents=True, exist_ok=True)
                (directory / marker).touch()

                self.run_build()

                self.build_pack.assert_not_called()
                self.client.download_file.assert_not_called()
                (directory / marker).unlink()

    def test_nothing_is_done_while_another_build_holds_the_lock(self):
        directory = self.directory()
        directory.mkdir(parents=True)
        holder = FileLock(directory / DIR_LOCK_FILE_NAME)
        holder.acquire()
        self.addCleanup(holder.release)

        self.run_build()

        self.build_pack.assert_not_called()
        self.client.download_file.assert_not_called()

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
        def download(*, output_path, **kwargs) -> Path:
            return write_h5(output_path / "spines.h5", datasets())

        self.client.download_file.side_effect = download
        self.build_pack.side_effect = build_spiny_morphology_pack_file

        self.run_build()

        pack = (self.directory() / PACK_FILE_NAME).read_bytes()
        info = json.loads((self.directory() / PACK_INFO_FILE_NAME).read_text())
        self.assertEqual(info["parts"], read_pack(pack).index["parts"])
        self.assertEqual(info["size"], len(pack))
        self.assertEqual(info["parts"]["full"][1], len(pack))


class TestFailedBuildInTheWorker(SpinyMorphologyPackTestCase):
    def test_a_failure_frees_the_lock_and_the_job_is_retried_once(self):
        asset = spines_asset_of()
        epoch = self.epoch()
        job = enqueue_build(
            JobQueue.LOW,
            epoch=epoch,
            morphology_id=uuid4(),
            asset_id=asset.id,
            access_token="token",
            project_context=self.project_context,
        )
        assert job is not None
        directory = pack_dir(epoch, asset.id)

        def fail(morphology_id, asset_id, directory, *, job_id, **kwargs):
            (directory / f"{PACK_FILE_NAME}.{job_id}.tmp").write_bytes(b"part")
            raise RuntimeError("the build failed")

        with (
            patch.object(service, "Client"),
            patch.object(service, "_build", side_effect=fail) as build,
        ):
            # A burst worker runs the retry too
            SimpleWorker([get_queue(JobQueue.LOW)], connection=self.redis).work(burst=True)

        self.assertEqual(build.call_count, 2)
        job = get_queue(JobQueue.LOW).fetch_job(job.id)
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
