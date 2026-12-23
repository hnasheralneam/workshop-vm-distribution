import logging
import logging.handlers
import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

LOG_FILE = os.getenv("LOG_FILE", "server.log")
if not os.path.isabs(LOG_FILE):
    LOG_FILE = str(Path(__file__).parent / LOG_FILE)

class _SecureRotatingFileHandler(logging.handlers.RotatingFileHandler):
    """RotatingFileHandler that keeps the log at 0600 across rotations.

    Every rollover creates a fresh log file with the process umask (often
    022, i.e. world-readable); re-apply 0600 after each rotation.
    """

    def doRollover(self):
        super().doRollover()
        try:
            os.chmod(self.baseFilename, 0o600)
        except OSError:
            pass


if not logging.getLogger().handlers:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(message)s",
        handlers=[
            _SecureRotatingFileHandler(LOG_FILE, maxBytes=5_000_000, backupCount=2, encoding="utf-8"),
            logging.StreamHandler(),
        ],
    )
    os.chmod(LOG_FILE, 0o600)
    # Rotated files from earlier runs may predate the 0600 policy.
    for rotated in Path(LOG_FILE).parent.glob(Path(LOG_FILE).name + ".*"):
        try:
            os.chmod(rotated, 0o600)
        except OSError:
            pass

log = logging.getLogger("app")
