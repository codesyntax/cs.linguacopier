"""Process-level lock for the background copy worker.

The worker assumes a single running process per instance. Cron or a systemd
timer can easily start a second run while a long job is still going, so the
worker takes an exclusive OS file lock before touching the queue. The lock is
released automatically when the process exits or dies.
"""

from App.config import getConfiguration
from contextlib import contextmanager
from logging import getLogger
from zc.lockfile import LockError
from zc.lockfile import LockFile

import os
import tempfile

log = getLogger("cs.linguacopier.worker")

#: Name of the lock file inside the instance's client home.
LOCK_FILE_NAME = "linguacopier-worker.lock"

#: Environment variable that overrides the lock file path.
LOCK_PATH_ENV = "LINGUACOPIER_WORKER_LOCK"


def get_worker_lock_path():
    """Return the path of the worker lock file.

    The default is the instance's client home, which Zope sets from the
    ``clienthome`` directive. ``LINGUACOPIER_WORKER_LOCK`` overrides it, so
    workers on different hosts can share a lock file. When no writable client
    home is available, fall back to the system temporary directory.
    """
    override = os.environ.get(LOCK_PATH_ENV)
    if override:
        return override
    try:
        home = getConfiguration().clienthome
    except Exception:  # no Zope configuration, e.g. a plain unit test
        home = None
    if home and os.path.isdir(home) and os.access(home, os.W_OK):
        return os.path.join(home, LOCK_FILE_NAME)
    home = os.environ.get("CLIENT_HOME")
    if home and os.path.isdir(home) and os.access(home, os.W_OK):
        return os.path.join(home, LOCK_FILE_NAME)
    return os.path.join(tempfile.gettempdir(), LOCK_FILE_NAME)


@contextmanager
def exclusive_worker_lock(path=None):
    """Yield ``True`` when this process holds the worker lock, else ``False``.

    A second worker gets ``LockError`` and must skip the run. The file is left
    in place: the lock is advisory and tied to the open file description, so
    unlinking it could let a third process create a different inode and defeat
    the exclusion.
    """
    path = path or get_worker_lock_path()
    parent = os.path.dirname(os.path.abspath(path))
    try:
        os.makedirs(parent, exist_ok=True)
        lock = LockFile(path)
    except LockError:
        log.warning(
            "Another linguacopier worker already holds the lock %s; skipping "
            "this run.",
            path,
        )
        yield False
        return
    except OSError as error:
        log.error("Could not acquire the linguacopier worker lock %s: %s", path, error)
        yield False
        return
    try:
        try:
            # The cron worker may run as root while a manual run runs as the
            # application user; let either open the same file.
            os.chmod(path, 0o666)
        except OSError:
            log.debug("Could not relax permissions on the worker lock %s", path)
        log.info("Acquired the linguacopier worker lock %s", path)
        yield True
    finally:
        lock.close()
