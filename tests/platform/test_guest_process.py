"""The rehearsals must watch the guest's QEMU, not the wrapper that the test driver starts."""
from pathlib import Path
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'platform/rehearsal'))
from guest_process import guest_process  # noqa: E402


class GuestProcess(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.proc = Path(directory.name)
        self.process(1, 0, 'systemd')
        self.process(10, 1, 'nixos-test-driv')
        self.process(20, 10, '..run-qemu-wrap')
        self.process(21, 10, '..run-qemu-wrap')

    def process(self, pid, parent, name):
        (self.proc / str(pid)).mkdir()
        (self.proc / str(pid) / 'stat').write_text(f'{pid} ({name}) S {parent} 10 10 0\n')

    def test_below_a_wrapper(self):
        self.process(30, 21, 'qemu-system-x86')
        self.process(31, 20, 'a) S 7 (b')
        self.process(32, 31, 'qemu-system-x86')
        self.assertEqual(guest_process(20, self.proc), 32)
        self.assertEqual(guest_process(21, self.proc), 30)

    def test_started_directly(self):
        self.process(30, 10, 'qemu-system-x86')
        self.assertEqual(guest_process(30, self.proc), 30)

    def test_none_or_two_are_refused(self):
        self.process(30, 21, 'qemu-system-x86')
        with self.assertRaises(ValueError):
            guest_process(20, self.proc)
        self.process(31, 21, 'qemu-system-x86')
        with self.assertRaises(ValueError):
            guest_process(21, self.proc)


if __name__ == '__main__':
    unittest.main()
