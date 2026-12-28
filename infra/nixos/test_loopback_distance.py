import socket
import socketserver
import threading
import time
import unittest

import loopback_distance


class Echo(socketserver.BaseRequestHandler):
    def handle(self):
        while data := self.request.recv(65536):
            self.request.sendall(data)


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def exchange(port, data):
    received = b""
    with socket.create_connection(("127.0.0.1", port), 10) as end:
        start = time.monotonic()
        sender = threading.Thread(target=lambda: (end.sendall(data), end.shutdown(socket.SHUT_WR)))
        sender.start()
        while part := end.recv(65536):
            received += part
        sender.join()
    return received, time.monotonic() - start


class LoopbackDistance(unittest.TestCase):
    def setUp(self):
        self.server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Echo)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.port = free_port()

    def test_every_byte_arrives_in_order_a_round_trip_later(self):
        data = bytes(range(256)) * 20000  # 5 MB: held back, not slowed down
        with loopback_distance.forward(self.port, self.server.server_address[1]) as distance:
            received, near = exchange(self.port, data)
            self.assertEqual(received, data)
            distance.round_trip = 0.4
            received, far = exchange(self.port, data)
            self.assertEqual(received, data)
        self.assertLess(near, 0.4)
        self.assertGreaterEqual(far, 0.4)
        self.assertLess(far, 3)
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", self.port), 1)

    def test_a_closed_far_end_closes_the_near_one(self):
        with loopback_distance.forward(self.port, free_port()):
            with socket.create_connection(("127.0.0.1", self.port), 10) as end:
                self.assertEqual(end.recv(1), b"")

    def test_a_taken_port_is_an_error(self):
        with self.assertRaises(OSError):
            with loopback_distance.forward(self.server.server_address[1], self.port):
                pass


if __name__ == "__main__":
    unittest.main()
