import asyncio
import time
import unittest

from app.utils.asyncio import run_async


class TestAsyncioUtils(unittest.TestCase):
    def test_run_async_basic(self):
        """Test run_async with a simple synchronous function."""

        def sync_fn(x: int, y: int) -> int:
            return x + y

        async def test():
            result = await run_async(sync_fn, 5, 3)
            self.assertEqual(result, 8)

        asyncio.run(test())

    def test_run_async_with_blocking_operation(self):
        """Test run_async with a function that would normally block."""

        def blocking_fn(duration: float) -> str:
            time.sleep(duration)
            return "completed"

        async def test():
            start_time = time.time()
            result = await run_async(blocking_fn, 0.1)
            elapsed = time.time() - start_time

            self.assertEqual(result, "completed")
            self.assertGreaterEqual(elapsed, 0.1)
            self.assertLess(elapsed, 0.2)  # Should not take much longer

        asyncio.run(test())
