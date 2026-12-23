import fcntl
import json
import os
import time
import uuid

#: A "{path}.*.tmp" file older than this is from a crashed write (a hard
#: crash between writing the tmp file and os.replace would otherwise leave
#: it forever) and is deleted on the next update.
STALE_TMP_SECONDS = 3600


def load(path):
    with open(path, "r") as f:
        return json.load(f)


def _remove_stale_tmps(path):
    """Delete stale "{path}.*.tmp" files left behind by crashed writes.

    Runs under the update lock before the new tmp file is created, so the
    tmp file of the in-flight write is never touched; only files older than
    STALE_TMP_SECONDS are removed, which no live write can reach."""
    now = time.time()
    directory = os.path.dirname(str(path)) or "."
    prefix = os.path.basename(str(path)) + "."
    try:
        names = os.listdir(directory)
    except OSError:
        return
    for name in names:
        if not (name.startswith(prefix) and name.endswith(".tmp")):
            continue
        full = os.path.join(directory, name)
        try:
            if now - os.path.getmtime(full) >= STALE_TMP_SECONDS:
                os.unlink(full)
        except OSError:
            pass


def update(path, fn, factory=list):
    with open(str(path) + ".lock", "w") as lockf:
        fcntl.flock(lockf.fileno(), fcntl.LOCK_EX)
        try:
            _remove_stale_tmps(path)
            try:
                data = load(path)
            except FileNotFoundError:
                data = factory()
            data = fn(data)
            tmp = f"{path}.{uuid.uuid4().hex}.tmp"
            try:
                with open(tmp, "w") as f:
                    os.fchmod(f.fileno(), 0o600)
                    json.dump(data, f, indent=2)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, str(path))
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
            return data
        finally:
            fcntl.flock(lockf.fileno(), fcntl.LOCK_UN)
