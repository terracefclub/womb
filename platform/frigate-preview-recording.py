"""Keep no preview video for a camera whose recording is off."""

from pathlib import Path

# Upstream always caches a camera's first frame, so at each hour boundary it
# encodes an mp4 preview even though should_write_frame() rejects later frames.
path = Path("frigate/output/preview.py")
source = path.read_text()
old = """        self.offline = False

        # always write the first frame
"""
new = """        self.offline = False

        if not self.config.record.enabled:
            return

        # always write the first frame
"""
if source.count(old) != 1:
    raise SystemExit("Unexpected Frigate preview recorder. Recheck the package patch.")
path.write_text(source.replace(old, new))
