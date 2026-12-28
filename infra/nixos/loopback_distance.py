"""A loopback TCP forward that can put a distance between its two ends (test_lease_host_vm.py).

The rented server is far from the builder (163 ms for a round trip on 2026-12-28), a virtual machine is not: a browser step
that acts before a page is ready passes here and fails there. Every byte arrives half a round trip after it was sent, in
order; opening a connection to the forward itself costs nothing, as only bytes are held back.
"""

import asyncio
from contextlib import contextmanager
import threading
import time


class Distance:
    round_trip = 0.0  # seconds; may change while connections are open


async def carry(reader, writer, distance):
    held = asyncio.Queue(maxsize=1024)

    async def send():
        while True:
            due, data = await held.get()
            await asyncio.sleep(max(0, due - time.monotonic()))
            if not data:
                writer.write_eof()
                return
            writer.write(data)
            await writer.drain()

    async def take():
        while True:
            data = await reader.read(65536)
            await held.put((time.monotonic() + distance.round_trip / 2, data))
            if not data:
                return
    await asyncio.gather(take(), send())


@contextmanager
def forward(port, target):
    """Forward 127.0.0.1:PORT to 127.0.0.1:TARGET; gives the Distance to set."""
    distance, loop, ready = Distance(), asyncio.new_event_loop(), threading.Event()
    failed = []

    async def serve(reader, writer):
        far = None
        ways = []
        try:
            far_reader, far = await asyncio.open_connection("127.0.0.1", target)
            ways = [asyncio.ensure_future(carry(reader, far, distance)), asyncio.ensure_future(carry(far_reader, writer, distance))]
            await asyncio.gather(*ways)
        except (OSError, asyncio.CancelledError):
            pass  # either end went away: so does the other
        finally:
            for way in ways:
                way.cancel()
            for end in (writer, far):
                if end is not None:
                    end.close()

    def run():
        asyncio.set_event_loop(loop)
        try:
            server = loop.run_until_complete(asyncio.start_server(serve, "127.0.0.1", port))
        except OSError as error:
            failed.append(error)
            return
        finally:
            ready.set()
        loop.run_forever()
        server.close()
        tasks = asyncio.all_tasks(loop)
        for task in tasks:
            task.cancel()
        loop.run_until_complete(asyncio.gather(*tasks, return_exceptions=True))
        loop.close()
    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    ready.wait()
    if failed:
        raise failed[0]
    try:
        yield distance
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=10)
