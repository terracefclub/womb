"""Exercise the ONVIF backport on a dedicated loop without camera dependencies."""

import asyncio
import logging
from pathlib import Path
import runpy
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


PATCH = Path(__file__).resolve().parents[2] / "platform" / "frigate-onvif-shutdown.py"
LOGGER = logging.getLogger("test-frigate-onvif")


class OnvifShutdownTest(unittest.TestCase):
    def setUp(self):
        source = runpy.run_path(str(PATCH))["SHUTDOWN"]
        scope = {"asyncio": asyncio, "logger": LOGGER}
        exec(compile(b"class Controller:\n" + source, str(PATCH), "exec"), scope)
        self.controller = scope["Controller"]()
        self.controller.cams = {}
        self.controller.config_subscriber = Mock()
        self.loop = asyncio.new_event_loop()
        self.controller.loop = self.loop
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.controller.loop_thread = self.thread
        self.thread.start()
        self.addCleanup(self.stop_fixture)

    def stop_fixture(self):
        if self.thread.is_alive():
            self.loop.call_soon_threadsafe(self.loop.stop)
            self.thread.join(timeout=2)
        if not self.thread.is_alive() and not self.loop.is_closed():
            self.loop.close()

    def start_poller(self, fail_during_cancel=False):
        async def poll():
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                if fail_during_cancel:
                    raise RuntimeError("synthetic failure while cancelling")
                raise

        async def start():
            task = asyncio.create_task(poll())
            await asyncio.sleep(0)
            return task

        return asyncio.run_coroutine_threadsafe(start(), self.loop).result(timeout=2)

    def test_close_drains_the_poller_and_closes_the_loop_without_a_camera(self):
        task = self.start_poller()
        self.assertFalse(task.done())
        with self.assertNoLogs(LOGGER, level=logging.WARNING):
            self.controller.close()
            self.controller.close()
        self.assertTrue(task.cancelled())
        self.assertEqual(asyncio.all_tasks(self.loop), set())
        self.assertFalse(self.thread.is_alive())
        self.assertTrue(self.loop.is_closed())
        self.controller.config_subscriber.stop.assert_called_once()

    def test_unexpected_task_error_remains_visible(self):
        task = self.start_poller(fail_during_cancel=True)
        with self.assertLogs(LOGGER, level=logging.ERROR) as logs:
            self.controller.close()
        self.assertTrue(task.done())
        self.assertIsInstance(logs.records[0].exc_info[1], RuntimeError)
        self.assertIn("ONVIF task failed during shutdown", logs.output[0])

    def test_timeout_is_reported_and_requests_cancellation_before_loop_stop(self):
        future = Mock()
        future.result.side_effect = TimeoutError

        def time_out(coroutine, loop):
            self.assertIs(loop, self.loop)
            coroutine.close()
            return future

        with patch.object(asyncio, "run_coroutine_threadsafe", side_effect=time_out), \
             self.assertLogs(LOGGER, level=logging.ERROR) as logs:
            self.controller.close()
        future.result.assert_called_once_with(timeout=5)
        future.cancel.assert_called_once()
        self.assertIn("Timed out shutting down ONVIF controller", logs.output[0])
        self.assertFalse(self.thread.is_alive())
        self.controller.config_subscriber.stop.assert_called_once()


if __name__ == "__main__":
    unittest.main()
