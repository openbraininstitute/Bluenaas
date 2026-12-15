import asyncio
import hashlib
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from http import HTTPStatus
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from entitysdk.common import ProjectContext
from entitysdk.types import AssetLabel, AssetStatus
from rq.job import JobStatus

from app.constants import DIR_LOCK_FILE_NAME, MAX_JOB_TIMEOUT, READY_MARKER_FILE_NAME
from app.core.exceptions import AppError
from app.domains.cell_morphology.spiny_morphology_pack import (
    SPINY_MORPHOLOGY_PACK_VERSION,
    NoSpinyMorphologyPackReason,
    SpinyMorphologyPackState,
)
from app.infrastructure.rq import JobQueue, get_queue
from app.infrastructure.storage.build_outcome import built, refused
from app.infrastructure.storage import spiny_morphology_pack as storage
from app.infrastructure.storage.epoch import CacheKind, rotate_epoch
from app.infrastructure.storage.spiny_morphology_pack import (
    FAILED_BUILD_TTL,
    PACK_FILE_NAME,
    PackInfo,
    build_job_id,
    note_refused_build,
    pack_dir,
    write_no_pack,
    write_pack_info,
)
from app.services.api.cell_morphology import spiny_morphology_pack as service
from tests.infrastructure.storage.build_jobs import finish
from tests.infrastructure.storage.spiny_morphology_pack_case import (
    MB,
    SpinyMorphologyPackTestCase,
    spines_asset_of,
)

PARTS = {"morphology": [0, 4], "view": [4, 8], "full": [8, 10]}


def auth_of(token: str = "token", expires_in: float = 3600, sub: str = "user"):
    return SimpleNamespace(
        access_token=token,
        decoded_token=SimpleNamespace(exp=int(time.time() + expires_in), sub=sub),
    )


class TestPackDir(SpinyMorphologyPackTestCase):
    def test_by_the_asset_whatever_its_declared_sha256(self):
        one, other = spines_asset_of(), spines_asset_of()

        self.assertEqual(one.sha256_digest, other.sha256_digest)
        self.assertNotEqual(pack_dir("e", one.id), pack_dir("e", other.id))
        text = str(one.id)
        self.assertEqual(
            pack_dir("e", one.id),
            self.storage
            / "spiny-morphology-pack"
            / "ee"
            / f"v{SPINY_MORPHOLOGY_PACK_VERSION}"
            / text[0]
            / text[1]
            / text[2:],
        )


class TestSpinyMorphologyPackStatus(SpinyMorphologyPackTestCase):
    def setUp(self):
        super().setUp()
        self.morphology_id = uuid4()

    def status_of(self, asset, user: str = "user"):
        # In a thread, as the route runs it
        with ThreadPoolExecutor(1) as pool:
            return pool.submit(
                service._get_or_build_pack,
                self.morphology_id,
                asset,
                user=user,
                access_token="token",
                project_context=self.project_context,
            ).result()

    def job_of(self, asset, queue: JobQueue):
        return get_queue(queue).fetch_job(build_job_id(self.epoch(), asset.id, queue))

    def test_ready(self):
        asset = spines_asset_of()
        directory = self.pack_dir_of(asset)
        write_pack_info(directory, PackInfo(size=10, sha256="abc", parts=PARTS))
        (directory / READY_MARKER_FILE_NAME).touch()

        status = self.status_of(asset)

        self.assertEqual(status.state, SpinyMorphologyPackState.READY)
        self.assertEqual((status.size, status.sha256, status.parts), (10, "abc", PARTS))
        self.assertEqual(self.queued_ids(JobQueue.LOW), [])

    def test_refused_by_its_marker(self):
        asset = spines_asset_of()
        write_no_pack(
            self.pack_dir_of(asset), NoSpinyMorphologyPackReason.INVALID_FILE, "no spines group"
        )

        status = self.status_of(asset)

        self.assertEqual(status.state, SpinyMorphologyPackState.REFUSED)
        self.assertEqual(status.reason, NoSpinyMorphologyPackReason.INVALID_FILE)

    def test_an_unreadable_marker_is_an_invalid_file(self):
        asset = spines_asset_of()
        (self.pack_dir_of(asset) / storage.NO_PACK_FILE_NAME).write_text("{")

        self.assertEqual(self.status_of(asset).reason, NoSpinyMorphologyPackReason.INVALID_FILE)

    def test_refused_without_a_job(self):
        for asset, reason in [
            (None, NoSpinyMorphologyPackReason.NO_SPINES),
            (spines_asset_of(2 * 2**30 + 1), NoSpinyMorphologyPackReason.TOO_LARGE),
        ]:
            with self.subTest(reason=reason):
                status = self.status_of(asset)

                self.assertEqual(status.state, SpinyMorphologyPackState.REFUSED)
                self.assertEqual(status.reason, reason)
                self.assertEqual(self.queued_ids(JobQueue.LOW), [])
                self.assertEqual(self.queued_ids(JobQueue.CPU4_MEM16), [])

    def test_the_queue_is_chosen_by_the_file_size(self):
        for size, queue in [
            (1, JobQueue.LOW),
            (300 * MB, JobQueue.LOW),
            (300 * MB + 1, JobQueue.CPU4_MEM16),
            (2 * 2**30, JobQueue.CPU4_MEM16),
        ]:
            with self.subTest(size=size):
                asset = spines_asset_of(size)

                status = self.status_of(asset)

                self.assertEqual(status.state, SpinyMorphologyPackState.BUILDING)
                self.assertIn(build_job_id(self.epoch(), asset.id, queue), self.queued_ids(queue))

    def test_the_job_queued(self):
        asset = spines_asset_of()

        self.status_of(asset)

        job = self.job_of(asset, JobQueue.LOW)
        self.assertEqual(
            job.id,
            f"spiny-morphology-pack-{self.epoch()}-v{SPINY_MORPHOLOGY_PACK_VERSION}-{asset.id}-low",
        )
        self.assertEqual(
            job.func_name, "app.job.handlers.cell_morphology.spiny_morphology_pack.build"
        )
        self.assertEqual(
            job.kwargs,
            {
                "morphology_id": self.morphology_id,
                "asset_id": asset.id,
                "version": SPINY_MORPHOLOGY_PACK_VERSION,
                "epoch": self.epoch(),
                "queue": "low",
                "user": "user",
                "access_token": "token",
                "project_context": self.project_context,
            },
        )
        self.assertNotIn("token", job.description)
        self.assertEqual(job.retries_left, 1)
        self.assertEqual(job.failure_ttl, FAILED_BUILD_TTL)
        self.assertEqual(job.timeout, MAX_JOB_TIMEOUT)
        self.assertEqual(
            job.failure_callback,
            storage.remove_build_leftovers,  # type: ignore[attr-defined]
        )

    def test_one_job_an_asset_even_for_the_same_declared_sha256(self):
        asset = spines_asset_of()
        self.status_of(asset)
        self.status_of(asset)
        self.status_of(spines_asset_of())

        self.assertEqual(len(self.queued_ids(JobQueue.LOW)), 2)

    def test_no_second_job_while_one_is_queued_or_started(self):
        asset = spines_asset_of()
        self.status_of(asset)
        job = self.job_of(asset, JobQueue.LOW)

        status = self.status_of(asset)
        self.assertEqual(status.state, SpinyMorphologyPackState.BUILDING)
        self.assertEqual(status.queue_position, 0)

        get_queue(JobQueue.LOW).remove(job)
        job.set_status(JobStatus.STARTED)
        self.assertEqual(self.status_of(asset).state, SpinyMorphologyPackState.BUILDING)

        self.assertEqual(self.queued_ids(JobQueue.LOW), [])

    def test_a_finished_job_without_a_pack_is_queued_again(self):
        asset = spines_asset_of()
        self.status_of(asset)
        job = self.job_of(asset, JobQueue.LOW)
        get_queue(JobQueue.LOW).remove(job)
        job.set_status(JobStatus.FINISHED)

        self.assertEqual(self.status_of(asset).state, SpinyMorphologyPackState.BUILDING)
        self.assertEqual(self.job_of(asset, JobQueue.LOW).get_status(), JobStatus.QUEUED)

    def test_a_finished_job_gives_what_it_settled_before_its_files_are_seen(self):
        for outcome, state in [
            (built(PackInfo(size=10, sha256="abc", parts=PARTS)), SpinyMorphologyPackState.READY),
            (refused(NoSpinyMorphologyPackReason.INVALID_FILE), SpinyMorphologyPackState.REFUSED),
        ]:
            with self.subTest(state=state):
                asset = spines_asset_of()
                self.status_of(asset)
                finish(self.job_of(asset, JobQueue.LOW), outcome)
                (self.pack_dir_of(asset) / PACK_FILE_NAME).write_bytes(b"pack")

                status = self.status_of(asset)

                self.assertEqual(status.state, state)
                self.assertEqual(self.queued_ids(JobQueue.LOW), [])
                self.assertEqual(self.job_of(asset, JobQueue.LOW).get_status(), JobStatus.FINISHED)

    def test_a_finished_job_gives_the_info_it_built(self):
        asset = spines_asset_of()
        self.status_of(asset)
        finish(
            self.job_of(asset, JobQueue.LOW), built(PackInfo(size=10, sha256="abc", parts=PARTS))
        )
        (self.pack_dir_of(asset) / PACK_FILE_NAME).write_bytes(b"pack")

        status = self.status_of(asset)

        self.assertEqual((status.size, status.sha256, status.parts), (10, "abc", PARTS))

    def test_built_by_a_job_but_its_pack_not_seen_yet_is_building_and_not_queued_again(self):
        asset = spines_asset_of()
        self.status_of(asset)
        finish(
            self.job_of(asset, JobQueue.LOW), built(PackInfo(size=10, sha256="abc", parts=PARTS))
        )

        status = self.status_of(asset)

        self.assertEqual(status.state, SpinyMorphologyPackState.BUILDING)
        self.assertEqual(self.queued_ids(JobQueue.LOW), [])
        self.assertEqual(self.job_of(asset, JobQueue.LOW).get_status(), JobStatus.FINISHED)

    def test_the_files_once_seen_come_before_the_job(self):
        asset = spines_asset_of()
        self.status_of(asset)
        finish(self.job_of(asset, JobQueue.LOW), refused(NoSpinyMorphologyPackReason.INVALID_FILE))
        directory = self.pack_dir_of(asset)
        write_pack_info(directory, PackInfo(size=10, sha256="abc", parts=PARTS))
        (directory / READY_MARKER_FILE_NAME).touch()

        self.assertEqual(self.status_of(asset).state, SpinyMorphologyPackState.READY)

    def test_a_user_whose_build_was_refused_the_file_is_failed_without_a_job(self):
        asset = spines_asset_of()
        note_refused_build(self.epoch(), asset.id, "user")

        status = self.status_of(asset)

        self.assertEqual(status.state, SpinyMorphologyPackState.FAILED)
        self.assertEqual(self.queued_ids(JobQueue.LOW), [])

        # Not the others
        self.assertEqual(
            self.status_of(asset, user="another").state, SpinyMorphologyPackState.BUILDING
        )
        job = self.job_of(asset, JobQueue.LOW)
        self.assertEqual(job.kwargs["user"], "another")

    def test_a_refusal_is_kept_for_ten_minutes(self):
        asset = spines_asset_of()
        note_refused_build(self.epoch(), asset.id, "user")

        (key,) = self.redis.keys("spiny-morphology-pack:refused:*")
        self.assertEqual(self.redis.ttl(key), storage.REFUSED_BUILD_TTL)
        self.assertEqual(storage.REFUSED_BUILD_TTL, 600)

    def test_the_build_after_a_refused_one_goes_to_the_front_once(self):
        waiting = spines_asset_of()
        self.status_of(waiting)
        asset = spines_asset_of()
        note_refused_build(self.epoch(), asset.id, "user")
        (key,) = self.redis.keys("spiny-morphology-pack:waited:*")
        self.assertEqual(self.redis.ttl(key), storage.WAITED_TTL)

        self.assertEqual(
            self.status_of(asset, user="another").state, SpinyMorphologyPackState.BUILDING
        )

        self.assertEqual(
            self.queued_ids(JobQueue.LOW),
            [
                build_job_id(self.epoch(), asset.id, JobQueue.LOW),
                build_job_id(self.epoch(), waiting.id, JobQueue.LOW),
            ],
        )
        self.assertEqual(self.redis.keys("spiny-morphology-pack:waited:*"), [])

        # A build queued again without a refusal waits its turn
        get_queue(JobQueue.LOW).remove(self.job_of(asset, JobQueue.LOW))
        self.job_of(asset, JobQueue.LOW).set_status(JobStatus.FINISHED)
        self.status_of(asset, user="another")

        self.assertEqual(
            self.queued_ids(JobQueue.LOW)[-1], build_job_id(self.epoch(), asset.id, JobQueue.LOW)
        )

    def test_a_dead_build_is_retried_once_then_failed_for_an_hour(self):
        asset = spines_asset_of()
        self.status_of(asset)
        job = self.job_of(asset, JobQueue.LOW)
        directory = self.pack_dir_of(asset)

        # Its worker died: the started registry still lists it, its heartbeat over
        (directory / DIR_LOCK_FILE_NAME).touch()
        (directory / f"{PACK_FILE_NAME}.{job.id}.tmp").write_bytes(b"part")
        self.abandon(job)

        status = self.status_of(asset)

        self.assertEqual(status.state, SpinyMorphologyPackState.BUILDING)
        self.assertEqual(list(directory.iterdir()), [])
        job = self.job_of(asset, JobQueue.LOW)
        self.assertEqual(job.get_status(), JobStatus.QUEUED)
        self.assertEqual(job.retries_left, 0)

        # The retry dies too
        self.abandon(job)

        self.assertEqual(self.status_of(asset).state, SpinyMorphologyPackState.FAILED)
        job = self.job_of(asset, JobQueue.LOW)
        self.assertEqual(job.get_status(), JobStatus.FAILED)
        self.assertAlmostEqual(self.redis.ttl(job.key), FAILED_BUILD_TTL, delta=5)
        self.assertEqual(self.queued_ids(JobQueue.LOW), [])

        # An hour later, the failed job has expired
        self.redis.delete(job.key)

        self.assertEqual(self.status_of(asset).state, SpinyMorphologyPackState.BUILDING)
        self.assertEqual(self.job_of(asset, JobQueue.LOW).retries_left, 1)

    def test_no_job_while_another_request_is_queueing_it(self):
        asset = spines_asset_of()
        job_id = build_job_id(self.epoch(), asset.id, JobQueue.LOW)
        self.redis.set(f"spiny-morphology-pack:enqueue:{job_id}", 1)

        self.assertEqual(self.status_of(asset).state, SpinyMorphologyPackState.BUILDING)
        self.assertEqual(self.queued_ids(JobQueue.LOW), [])

        self.redis.delete(f"spiny-morphology-pack:enqueue:{job_id}")
        self.status_of(asset)

        self.assertEqual(self.queued_ids(JobQueue.LOW), [job_id])
        self.assertIsNone(self.redis.get(f"spiny-morphology-pack:enqueue:{job_id}"))

    def test_the_epoch_is_read_on_each_request_and_no_directory_is_created(self):
        asset = spines_asset_of()
        self.status_of(asset)
        first = self.epoch()

        rotate_epoch(CacheKind.SPINY_MORPHOLOGY_PACK)
        self.status_of(asset)

        self.assertNotEqual(self.epoch(), first)
        self.assertEqual(
            set(self.queued_ids(JobQueue.LOW)),
            {
                build_job_id(first, asset.id, JobQueue.LOW),
                build_job_id(self.epoch(), asset.id, JobQueue.LOW),
            },
        )
        self.assertEqual(list(self.storage.iterdir()), [])

    def test_the_api_imports_nothing_of_the_worker(self):
        worker_only = ["h5py", "DracoPy", "filelock", "app.core.spiny_morphology_pack"]
        script = (
            "import sys; import app.routes.cell_morphology; "
            "import app.infrastructure.storage.spiny_morphology_pack; "
            f"print([m for m in sys.modules if m.split('.')[0] in {worker_only} "
            "or m.startswith('app.core.spiny_morphology_pack')])"
        )
        result = subprocess.run(
            [sys.executable, "-c", script], capture_output=True, text=True, check=True
        )

        self.assertEqual(result.stdout.strip().splitlines()[-1], "[]")


class TestVersion(SpinyMorphologyPackTestCase):
    async def _status(self, version: int):
        return await service.get_spiny_morphology_pack_status(
            uuid4(), version, auth=auth_of(), project_context=self.project_context
        )

    def test_another_version_is_refused_before_entitycore_is_asked(self):
        with patch.object(service, "get_entity_or_not_found") as get_entity:
            with self.assertRaises(AppError) as raised:
                asyncio.run(self._status(SPINY_MORPHOLOGY_PACK_VERSION + 1))

        self.assertEqual(raised.exception.http_status_code, HTTPStatus.CONFLICT)
        self.assertIn(f"version {SPINY_MORPHOLOGY_PACK_VERSION}", raised.exception.message)
        get_entity.assert_not_called()
        self.assertEqual(self.queued_ids(JobQueue.LOW), [])


class TestGetSpinesAsset(SpinyMorphologyPackTestCase):
    def setUp(self):
        super().setUp()
        self.morphology_id = uuid4()
        self.asset = spines_asset_of()
        other = SimpleNamespace(id=uuid4(), label=AssetLabel.morphology, is_directory=False, size=1)
        self.morphology = SimpleNamespace(assets=[other, self.asset])
        patcher = patch.object(service, "user_client")
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch.object(service, "get_entity_or_not_found", return_value=self.morphology)
        self.get_entity = patcher.start()
        self.addCleanup(patcher.stop)

    def get(self, auth=None, project_context=None):
        return service._get_spines_asset(
            self.morphology_id,
            auth=auth or auth_of(),
            project_context=project_context or self.project_context,
        )

    def test_the_asset_labelled_morphology_with_spines(self):
        self.assertIs(self.get(), self.asset)

    def test_an_asset_still_uploading_is_none(self):
        self.asset.status = AssetStatus.uploading

        self.assertIsNone(self.get())

    def test_an_asset_without_a_status_is_taken(self):
        self.asset.status = None

        self.assertIs(self.get(), self.asset)

    def test_none_without_one(self):
        self.morphology.assets = [self.morphology.assets[0]]

        self.assertIsNone(self.get())

    def test_access_found_is_kept_for_the_reads_that_follow(self):
        for _ in range(3):
            self.assertIs(self.get(), self.asset)

        self.assertEqual(self.get_entity.call_count, 1)

    def test_a_morphology_without_spines_is_kept_too(self):
        self.morphology.assets = []
        for _ in range(2):
            self.assertIsNone(self.get())

        self.assertEqual(self.get_entity.call_count, 1)

    def test_kept_per_user_and_project(self):
        self.get()
        self.get(auth=auth_of("another"))
        self.get(project_context=ProjectContext(project_id=uuid4(), virtual_lab_id=uuid4()))

        self.assertEqual(self.get_entity.call_count, 3)

    def test_asked_again_once_it_is_old(self):
        self.get()

        later = time.monotonic() + service.ACCESS_SECONDS + 1
        with patch("app.utils.expiring.time.monotonic", return_value=later):
            self.get()

        self.assertEqual(self.get_entity.call_count, 2)

    def test_not_kept_past_the_token(self):
        self.get(auth=auth_of(expires_in=-1))
        self.get(auth=auth_of(expires_in=-1))

        self.assertEqual(self.get_entity.call_count, 2)

    def test_no_access_is_not_kept(self):
        self.get_entity.side_effect = AppError(
            message="no", error_code=None, http_status_code=HTTPStatus.NOT_FOUND
        )

        for _ in range(2):
            with self.assertRaises(AppError):
                self.get()

        self.assertEqual(self.get_entity.call_count, 2)


class TestPackFile(SpinyMorphologyPackTestCase):
    def build(self, asset, content: bytes = b"0123456789") -> str:
        directory = self.pack_dir_of(asset)
        sha256 = hashlib.sha256(content).hexdigest()
        (directory / PACK_FILE_NAME).write_bytes(content)
        write_pack_info(directory, PackInfo(size=len(content), sha256=sha256, parts=PARTS))
        return sha256

    def test_not_built(self):
        for asset in [None, spines_asset_of()]:
            with self.subTest(asset=asset), self.assertRaises(AppError) as raised:
                service._pack_response(asset, "ab")

            self.assertEqual(raised.exception.http_status_code, HTTPStatus.NOT_FOUND)
        self.assertEqual(list(self.storage.iterdir()), [])

    def test_built(self):
        asset = spines_asset_of()
        sha256 = self.build(asset)

        with self.assertRaises(AppError) as raised:
            service._pack_response(asset, sha256)
        self.assertEqual(raised.exception.http_status_code, HTTPStatus.NOT_FOUND)

        directory = pack_dir(self.epoch(), asset.id)
        (directory / READY_MARKER_FILE_NAME).touch()
        response = service._pack_response(asset, sha256)

        self.assertEqual(response.path, directory / PACK_FILE_NAME)
        self.assertEqual(response.headers["etag"], f'"{sha256}"')
        self.assertEqual(response.headers["cache-control"], "private, max-age=86400, immutable")
        self.assertEqual(response.media_type, "application/octet-stream")

    def test_built_moments_ago_its_job_says_what_it_is(self):
        asset = spines_asset_of()
        content = b"0123456789"
        sha256 = hashlib.sha256(content).hexdigest()
        directory = self.pack_dir_of(asset)
        (directory / PACK_FILE_NAME).write_bytes(content)
        job = storage.enqueue_build(
            JobQueue.LOW,
            epoch=self.epoch(),
            morphology_id=uuid4(),
            asset_id=asset.id,
            user="user",
            access_token="token",
            project_context=self.project_context,
        )
        assert job is not None
        finish(job, built(PackInfo(size=len(content), sha256=sha256, parts=PARTS)))

        response = service._pack_response(asset, sha256)

        self.assertEqual(response.path, directory / PACK_FILE_NAME)
        self.assertEqual(response.headers["etag"], f'"{sha256}"')

        (directory / PACK_FILE_NAME).unlink()
        with self.assertRaises(AppError) as raised:
            service._pack_response(asset, sha256)
        self.assertEqual(raised.exception.http_status_code, HTTPStatus.NOT_FOUND)

    def test_another_sha256_is_a_conflict(self):
        asset = spines_asset_of()
        self.build(asset)
        (pack_dir(self.epoch(), asset.id) / READY_MARKER_FILE_NAME).touch()

        with self.assertRaises(AppError) as raised:
            service._pack_response(asset, "0" * 64)

        self.assertEqual(raised.exception.http_status_code, HTTPStatus.CONFLICT)
