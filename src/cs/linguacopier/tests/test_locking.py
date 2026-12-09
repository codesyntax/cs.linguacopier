"""Tests for the background worker lock."""

from cs.linguacopier import worker
from cs.linguacopier.locking import exclusive_worker_lock
from cs.linguacopier.locking import get_worker_lock_path
from cs.linguacopier.locking import LOCK_FILE_NAME
from cs.linguacopier.locking import LOCK_PATH_ENV
from unittest import mock
from zc.lockfile import LockFile

import os
import tempfile
import unittest


class FakeApp:
    """The minimal app root interface ``worker.main`` needs."""

    def __init__(self, sites):
        self._sites = sites

    def objectValues(self):
        return self._sites


class TestWorkerLock(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.path = os.path.join(self.tmpdir, LOCK_FILE_NAME)
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        if os.path.exists(self.path):
            os.unlink(self.path)
        os.rmdir(self.tmpdir)

    def test_lock_is_exclusive(self):
        with exclusive_worker_lock(self.path) as first:
            self.assertTrue(first)
            with exclusive_worker_lock(self.path) as second:
                self.assertFalse(second)

    def test_lock_is_released(self):
        with exclusive_worker_lock(self.path) as first:
            self.assertTrue(first)
        with exclusive_worker_lock(self.path) as second:
            self.assertTrue(second)

    def test_env_override(self):
        with mock.patch.dict(os.environ, {LOCK_PATH_ENV: self.path}):
            self.assertEqual(get_worker_lock_path(), self.path)

    def test_default_path_is_named(self):
        env = dict(os.environ)
        env.pop(LOCK_PATH_ENV, None)
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertTrue(get_worker_lock_path().endswith(LOCK_FILE_NAME))

    def test_lock_mode_is_writable_by_other_users(self):
        with exclusive_worker_lock(self.path):
            self.assertEqual(os.stat(self.path).st_mode & 0o777, 0o666)

    def test_main_skips_when_lock_is_held(self):
        lock = LockFile(self.path)
        try:
            with mock.patch.dict(os.environ, {LOCK_PATH_ENV: self.path}):
                with mock.patch(
                    "cs.linguacopier.worker.process_pending_jobs"
                ) as process:
                    worker.main(FakeApp([object()]))
        finally:
            lock.close()

        process.assert_not_called()

    def test_main_processes_when_lock_is_free(self):
        with mock.patch.dict(os.environ, {LOCK_PATH_ENV: self.path}):
            with mock.patch("plone.base.interfaces.IPloneSiteRoot") as site_iface:
                site_iface.providedBy.return_value = True
                with mock.patch(
                    "cs.linguacopier.worker.process_pending_jobs"
                ) as process:
                    worker.main(FakeApp([object()]))

        process.assert_called_once()
