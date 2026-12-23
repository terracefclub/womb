"""Stop Frigate's ZeroMQ proxies without closing another thread's sockets."""

from pathlib import Path

# Context.destroy() closes every socket from the calling thread while the proxy
# thread is still receiving on them, which segfaults libzmq. Context.term() only
# interrupts the proxy, which then closes its own sockets.
RUN = """        incoming = self.context.socket(zmq.XSUB)
        incoming.bind(SOCKET_PUB)
        outgoing = self.context.socket(zmq.XPUB)
        outgoing.bind(SOCKET_SUB)

        # Blocking: This will unblock (via exception) when we destroy the context
        # The incoming and outgoing sockets will be closed automatically
        # when the context is destroyed as well.
        try:
            zmq.proxy(incoming, outgoing)
        except zmq.ZMQError:
            pass
"""
OWNED_RUN = """        try:
            with (
                self.context.socket(zmq.XSUB) as incoming,
                self.context.socket(zmq.XPUB) as outgoing,
            ):
                incoming.linger = outgoing.linger = 0
                incoming.bind(SOCKET_PUB)
                outgoing.bind(SOCKET_SUB)
                zmq.proxy(incoming, outgoing)
        except zmq.ZMQError:
            pass
"""
STOP = """        # destroying the context will tell the proxy to stop
        self.context.destroy({})
        self.runner.join()
"""
TERM = """        self.context.term()
        self.runner.join()
"""

for name, linger in [("zmq_proxy", "linger=0"), ("object_detector_signaler", "")]:
    path = Path(f"frigate/comms/{name}.py")
    source = path.read_text()
    for old, new in [(RUN, OWNED_RUN), (STOP.format(linger), TERM)]:
        if source.count(old) != 1:
            raise SystemExit(f"Unexpected Frigate proxy in {name}. Recheck the package patch.")
        source = source.replace(old, new)
    path.write_text(source)
