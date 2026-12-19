"""Use Python 3.13's native tracking option in the pinned Frigate package."""

from hashlib import sha256
from pathlib import Path

path = Path("frigate/util/image.py")
source = path.read_bytes()
before, match, remainder = source.partition(b"class UntrackedSharedMemory(")
old_wrapper, after_match, after = remainder.partition(b"class SharedMemoryFrameManager")
if (
    not match
    or not after_match
    or sha256(match + old_wrapper).hexdigest()
    != "07cd7246a01cbc54a448b1aab20f1fa865cb4b1f8c49ee902e0a904fc190804c"
):
    raise SystemExit("Unexpected Frigate shared memory wrapper. Recheck the package patch.")

wrapper = b"""class UntrackedSharedMemory(_mpshm.SharedMemory):
    def __init__(self, name=None, create=False, size=0, *, track=False):
        super().__init__(name=name, create=create, size=size, track=track)


"""
before = before.replace(b"import threading\n", b"").replace(
    b"from multiprocessing import resource_tracker as _mprt\n", b""
)
path.write_bytes(before + wrapper + after_match + after)
