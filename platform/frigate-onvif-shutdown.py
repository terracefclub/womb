"""Backport the ONVIF shutdown from Frigate #24402 to the pinned source."""

from hashlib import sha256
from pathlib import Path

# https://github.com/blakeblackshear/frigate/pull/24402
SHUTDOWN = b'''    async def _shutdown(self) -> None:
        """Drain ONVIF tasks, then close the camera sessions."""
        async with asyncio.timeout(4):
            tasks = [task for task in asyncio.all_tasks() if task is not asyncio.current_task()]
            for task in tasks:
                task.cancel()
            for result in await asyncio.gather(*tasks, return_exceptions=True):
                if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError):
                    logger.error("ONVIF task failed during shutdown", exc_info=result)
            for camera in list(self.cams):
                await self._close_camera(camera)

    def close(self) -> None:
        """Gracefully shut down the ONVIF controller."""
        if not hasattr(self, "loop") or self.loop.is_closed():
            return

        logger.info("Exiting ONVIF controller...")
        future = asyncio.run_coroutine_threadsafe(self._shutdown(), self.loop)
        try:
            future.result(timeout=5)
        except TimeoutError:
            future.cancel()
            logger.error("Timed out shutting down ONVIF controller")
        except Exception:
            logger.exception("ONVIF controller shutdown failed")
        finally:
            try:
                self.config_subscriber.stop()
            finally:
                self.loop.call_soon_threadsafe(self.loop.stop)
                self.loop_thread.join(timeout=5)
                if self.loop_thread.is_alive():
                    logger.error("Timed out stopping ONVIF event loop")
                else:
                    self.loop.close()
'''


if __name__ == "__main__":
    path = Path("frigate/ptz/onvif.py")
    before, marker, old_shutdown = path.read_bytes().partition(b"    def close(self) -> None:\n")
    if (
        not marker
        or sha256(marker + old_shutdown).hexdigest()
        != "5736607e230d88455de54eb0359bde48bbbbfd48b6b15dc1ad59250209ce3c61"
    ):
        raise SystemExit("Unexpected Frigate ONVIF shutdown. Recheck the package patch.")
    path.write_bytes(before + SHUTDOWN)
