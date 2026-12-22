import asyncio
import unittest
from unittest.mock import Mock, patch

from rq.job import JobStatus as RQJobStatus

from app.constants import NULL_CID
from app.utils.rq_job import _job_status_monitor


class TestJobStatusMonitor(unittest.TestCase):
    """Test suite for _job_status_monitor function."""

    def setUp(self):
        """Set up test fixtures."""
        self.mock_job = Mock()
        self.mock_job.id = "test-job-123"

    @patch("app.utils.rq_job.JobStream")
    @patch("app.utils.rq_job.run_async")
    def test_queue_position_updates(self, mock_run_async, mock_stream):
        """Test that queue position updates are sent correctly."""

        async def test():
            mock_stream_instance = mock_stream.return_value

            status_sequence = [RQJobStatus.QUEUED] * 3 + [RQJobStatus.FINISHED]
            position_sequence = [5, 3, 1]

            call_count = [0]
            position_index = [0]

            def get_status_side_effect():
                idx = call_count[0]
                call_count[0] += 1
                if idx < len(status_sequence):
                    return status_sequence[idx]
                return RQJobStatus.FINISHED

            def get_position_side_effect():
                idx = position_index[0]
                position_index[0] += 1
                if idx < len(position_sequence):
                    return position_sequence[idx]
                return None

            async_call_count = [0]

            def run_async_router(fn):
                async_call_count[0] += 1
                # Every other call is get_position
                if async_call_count[0] % 2 == 0:
                    return get_position_side_effect()
                return get_status_side_effect()

            mock_run_async.side_effect = run_async_router

            await _job_status_monitor(
                self.mock_job,
                poll_interval=0.01,
            )

            # Verify position updates were sent (positions 5, 3, 1 are all different)
            assert mock_stream_instance.send_status.call_count >= 3

        asyncio.run(test())

    @patch("app.utils.rq_job.JobStream")
    @patch("app.utils.rq_job.run_async")
    @patch("app.utils.rq_job.logger")
    def test_exception_handling_in_monitor(self, mock_logger, mock_run_async, mock_stream):
        """Test that exceptions in the monitor loop are caught and logged."""

        async def test():
            mock_run_async.side_effect = Exception("Test error")

            # Should not raise exception, but log it
            await _job_status_monitor(
                self.mock_job,
                poll_interval=0.01,
            )

            # Verify error was logged
            mock_logger.error.assert_called_once()
            assert "Error monitoring job status" in str(mock_logger.error.call_args)

        asyncio.run(test())

    @patch("app.utils.rq_job.JobStream")
    @patch("app.utils.rq_job.run_async")
    def test_monitor_stops_after_terminal_state(self, mock_run_async, mock_stream):
        async def run_async_side_effect(fn):
            return fn()

        mock_run_async.side_effect = run_async_side_effect
        running = [
            RQJobStatus.SCHEDULED,
            RQJobStatus.DEFERRED,
            RQJobStatus.QUEUED,
            RQJobStatus.STARTED,
        ]

        for terminal in (RQJobStatus.FINISHED, RQJobStatus.FAILED, RQJobStatus.CANCELED):
            with self.subTest(terminal=terminal):
                job = Mock(id="test-job-123")
                job.get_status.side_effect = [*running, terminal]

                asyncio.run(_job_status_monitor(job, poll_interval=0.001))

                self.assertEqual(job.get_status.call_count, len(running) + 1)


class TestDispatchCidPropagation(unittest.TestCase):
    """Test that dispatch() includes cid in job meta."""

    @patch("app.utils.rq_job.asyncio")
    @patch("app.utils.rq_job.redis_stream_reader")
    @patch("app.utils.rq_job.JobStream")
    @patch("app.utils.rq_job.run_async")
    @patch("app.utils.rq_job.cid_var")
    def test_dispatch_includes_cid_when_set(
        self, mock_cid_var, mock_run_async, mock_stream, mock_reader, mock_asyncio
    ):
        from app.utils.rq_job import dispatch

        mock_cid_var.get.return_value = "abc12345"
        mock_queue = Mock()
        mock_job = Mock()
        mock_job.id = "job-1"

        async def run_async_impl(fn):
            return fn()

        mock_run_async.side_effect = run_async_impl
        mock_queue.enqueue.return_value = mock_job

        async def test():
            await dispatch(mock_queue, "some.func")

        asyncio.run(test())

        call_kwargs = mock_queue.enqueue.call_args
        meta = call_kwargs.kwargs["meta"]
        self.assertEqual(meta["cid"], "abc12345")

    @patch("app.utils.rq_job.asyncio")
    @patch("app.utils.rq_job.redis_stream_reader")
    @patch("app.utils.rq_job.JobStream")
    @patch("app.utils.rq_job.run_async")
    @patch("app.utils.rq_job.cid_var")
    def test_dispatch_passes_none_cid_when_no_context(
        self, mock_cid_var, mock_run_async, mock_stream, mock_reader, mock_asyncio
    ):
        from app.utils.rq_job import dispatch

        mock_cid_var.get.return_value = None
        mock_queue = Mock()
        mock_job = Mock()
        mock_job.id = "job-2"

        async def run_async_impl(fn):
            return fn()

        mock_run_async.side_effect = run_async_impl
        mock_queue.enqueue.return_value = mock_job

        async def test():
            await dispatch(mock_queue, "some.func")

        asyncio.run(test())

        call_kwargs = mock_queue.enqueue.call_args
        meta = call_kwargs.kwargs["meta"]
        self.assertIsNone(meta["cid"])


class TestDispatchTimeout(unittest.TestCase):
    def test_a_job_may_not_outlive_the_retired_cache_epochs(self):
        from app.config.settings import settings
        from app.constants import MAX_JOB_TIMEOUT
        from app.utils.rq_job import dispatch

        mock_queue = Mock()

        with self.assertRaises(ValueError):
            asyncio.run(dispatch(mock_queue, "some.func", timeout=MAX_JOB_TIMEOUT + 1))

        mock_queue.enqueue.assert_not_called()
        self.assertGreater(settings.CACHE_RETIRED_MAX_AGE, MAX_JOB_TIMEOUT)


class TestFailureSuccessHandlersCid(unittest.TestCase):
    """Test that on_failure/on_success handlers bind cid to loguru."""

    @patch("app.utils.rq_job.logger")
    @patch("app.utils.rq_job.JobStream")
    def test_on_failure_handler_binds_cid(self, mock_stream_cls, mock_logger):
        from app.utils.rq_job import on_failure_default_handler

        job = Mock()
        job.id = "job-fail"
        job.meta = {"cid": "xk9abr2m", "stream_ctx": None}

        on_failure_default_handler(job, None, ValueError, ValueError("boom"), None)

        mock_logger.contextualize.assert_called_once_with(cid="xk9abr2m")

    @patch("app.utils.rq_job.logger")
    @patch("app.utils.rq_job.JobStream")
    def test_on_success_handler_binds_cid(self, mock_stream_cls, mock_logger):
        from app.utils.rq_job import on_success_default_handler

        job = Mock()
        job.id = "job-ok"
        job.meta = {"cid": "ab3cd4ef", "stream_ctx": None}

        on_success_default_handler(job, None, "result")

        mock_logger.contextualize.assert_called_once_with(cid="ab3cd4ef")

    @patch("app.utils.rq_job.logger")
    @patch("app.utils.rq_job.JobStream")
    def test_on_failure_handler_fallback_cid(self, mock_stream_cls, mock_logger):
        from app.utils.rq_job import on_failure_default_handler

        job = Mock()
        job.id = "job-no-cid"
        job.meta = {"stream_ctx": None}

        on_failure_default_handler(job, None, ValueError, ValueError("boom"), None)

        mock_logger.contextualize.assert_called_once_with(cid=NULL_CID)


if __name__ == "__main__":
    unittest.main()
