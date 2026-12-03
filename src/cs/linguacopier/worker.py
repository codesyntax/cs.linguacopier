"""Background worker for copy jobs.

Run it as an external command against the same database, scheduled by cron or a
systemd timer. The package ships a ``linguacopier-worker`` console script that
boots the instance from its configuration file, so the worker can be scheduled
by name without knowing where the package is installed (handy in containers)::

    linguacopier-worker /path/to/instance/etc/zope.conf

It can also be run through the instance's own script, which is convenient
during development::

    bin/instance run src/cs/linguacopier/worker.py

It drains the queued copy jobs oldest-first, copying each in chunks of a
configured size and committing between them, so a large copy is not one giant
transaction. Progress and a resume cursor are stored on the job, so a worker
restarted mid-job resumes where it stopped, and a job can be cancelled at a
chunk boundary. It writes a heartbeat so the control panel can tell whether a
worker is running.
"""

from AccessControl.SecurityManagement import getSecurityManager
from AccessControl.SecurityManagement import newSecurityManager
from AccessControl.SecurityManagement import setSecurityManager
from cs.linguacopier.copier import ContentCopier
from cs.linguacopier.copier import CopyError
from cs.linguacopier.interfaces import ICopyJobQueue
from cs.linguacopier.jobs import CANCELLED
from cs.linguacopier.jobs import DONE
from cs.linguacopier.jobs import FAILED
from cs.linguacopier.jobs import get_job_store
from cs.linguacopier.jobs import now
from cs.linguacopier.jobs import RUNNING
from cs.linguacopier.locking import exclusive_worker_lock
from cs.linguacopier.settings import get_settings
from logging import getLogger
from plone import api
from ZODB.POSException import ConflictError
from zope.component import getUtility
from zope.component.hooks import setSite

import argparse
import transaction

log = getLogger("cs.linguacopier.worker")

#: How many times a database conflict is retried before giving up on a chunk.
MAX_CONFLICT_RETRIES = 10


def process_pending_jobs(portal=None, max_jobs=None):
    """Execute the pending copy jobs, oldest first.

    Returns the number of jobs processed.
    """
    if portal is None:
        portal = api.portal.get()
    setSite(portal)
    settings = get_settings()
    # Prune and heartbeat are committed together, so a run's housekeeping
    # sticks even when there is nothing to process.
    _housekeeping(portal, settings)

    previous = getSecurityManager()
    try:
        _become_user(portal, settings.worker_user)
        queue = getUtility(ICopyJobQueue)
        processed = 0
        for job in queue.pending():
            if max_jobs is not None and processed >= max_jobs:
                break
            _run_job(portal, job, settings)
            processed += 1
    finally:
        setSecurityManager(previous)
    return processed


def _housekeeping(portal, settings):
    """Prune finished jobs and write the heartbeat, retrying conflicts."""
    for _attempt in range(MAX_CONFLICT_RETRIES):
        try:
            _prune(settings)
            _write_heartbeat(portal)
            transaction.commit()
            return
        except ConflictError:
            transaction.abort()
    log.warning("Could not prune or write the copy worker heartbeat")


def _run_job(portal, job, settings):
    if job.status == CANCELLED:
        return
    job = _claim_job(job)
    if job is None or job.status == CANCELLED:
        return

    try:
        context = _resolve_context(portal, job.params)
    except Exception as e:
        _mark_failed(job, e)
        return

    copier = ContentCopier(context)
    copier.translate = bool(job.params.get("translate", False))
    units = [
        (item, language)
        for item in copier.items_to_copy(
            bool(job.params.get("include_context", False)),
            bool(job.params.get("include_children", False)),
        )
        for language in job.params.get("target_languages", [])
    ]

    if not job.progress.get("total"):
        # The plan is fixed on the first run; resuming must not re-base it.
        job = _freeze_total(job, len(units))
        if job is None:
            return
    chunk_size = max(1, int(settings.chunk_size))
    max_retries = max(0, int(settings.max_retries))

    while int(getattr(job, "cursor", None) or 0) < len(units):
        if job.cancel_requested:
            _finish(job, CANCELLED)
            log.info(
                "Copy job %s cancelled at %s/%s",
                job.id,
                getattr(job, "cursor", None),
                len(units),
            )
            return
        _touch_heartbeat(portal)
        job = _run_chunk(portal, job, copier, units, chunk_size, max_retries)
        if job is None:
            return
        log.info(
            "Copy job %s progress %s/%s",
            job.id,
            getattr(job, "cursor", None),
            len(units),
        )

    # A cancellation that arrived during the last chunk still counts.
    _finish(job, CANCELLED if job.cancel_requested else DONE)
    log.info("Copy job %s finished: %s", job.id, job.status)


def _claim_job(job):
    """Mark ``job`` running, retrying conflicts with a racing UI action."""
    job_id = job.id
    for _attempt in range(MAX_CONFLICT_RETRIES):
        if job.status == CANCELLED:
            return job
        job.status = RUNNING
        job.started = now()
        try:
            transaction.commit()
            return job
        except ConflictError:
            transaction.abort()
            job = getUtility(ICopyJobQueue).get(job_id)
            if job is None:
                return None
    log.warning("Copy job %s could not be claimed; leaving it queued", job_id)
    return None


def _freeze_total(job, total):
    """Store the job's plan size once, retrying conflicts."""
    job_id = job.id
    for _attempt in range(MAX_CONFLICT_RETRIES):
        if job.progress.get("total"):
            return job
        job.progress["total"] = total
        try:
            transaction.commit()
            return job
        except ConflictError:
            transaction.abort()
            job = getUtility(ICopyJobQueue).get(job_id)
            if job is None:
                return None
    log.warning("Copy job %s could not store its total", job_id)
    return None


def _run_chunk(portal, job, copier, units, chunk_size, max_retries):
    """Copy one chunk and commit it, retrying conflicts and failures.

    The chunk is re-sliced from the stored cursor on every retry, so a
    conflict with a web request never re-copies or re-counts units that were
    already committed. Returns the (possibly reloaded) job on success, or
    ``None`` when the job is gone or the retries are exhausted.
    """
    job_id = job.id
    attempts = 0
    conflicts = 0
    while True:
        index = int(getattr(job, "cursor", None) or 0)
        if index >= len(units):
            return job
        chunk = units[index : index + chunk_size]
        new_cursor = index + len(chunk)
        try:
            for item, language in chunk:
                _record_result(job, copier.copy_item(item, language))
            job.cursor = max(index, new_cursor)
            job.progress["conflicts"] = job.progress.get("conflicts", 0) + conflicts
            transaction.commit()
        except ConflictError:
            transaction.abort()
            conflicts += 1
            job = getUtility(ICopyJobQueue).get(job_id)
            if job is None:
                log.warning("Copy job %s disappeared; stopping", job_id)
                return None
            if job.cancel_requested:
                return job
            if conflicts > MAX_CONFLICT_RETRIES:
                job.progress["conflicts"] = job.progress.get("conflicts", 0) + conflicts
                _mark_failed(job, "too many database conflicts")
                return None
            log.warning(
                "Copy job %s commit conflict; retrying from cursor %s",
                job_id,
                getattr(job, "cursor", None),
            )
            continue
        except Exception as e:
            transaction.abort()
            attempts += 1
            job = getUtility(ICopyJobQueue).get(job_id)
            if job is None:
                log.warning("Copy job %s disappeared; stopping", job_id)
                return None
            if job.cancel_requested:
                return job
            if conflicts:
                job.progress["conflicts"] = job.progress.get("conflicts", 0) + conflicts
            if attempts > max_retries:
                _mark_failed(job, e)
                return None
            log.warning("Copy job %s chunk failed, retrying (%s)", job_id, attempts)
            continue
        return job


def _touch_heartbeat(portal, retries=3):
    """Refresh the worker heartbeat in its own transaction.

    The heartbeat must not share the chunk transaction: a web request that
    writes the job store would otherwise abort the chunk. Failing to refresh
    it is not fatal.
    """
    for _attempt in range(retries + 1):
        try:
            get_job_store(portal).worker_heartbeat = now()
            transaction.commit()
            return True
        except ConflictError:
            transaction.abort()
        except Exception:
            transaction.abort()
            log.warning("Could not write the copy worker heartbeat", exc_info=True)
            return False
    log.warning("Could not write the copy worker heartbeat")
    return False


def _record_result(job, result):
    job.progress["processed"] += 1
    if isinstance(result, CopyError):
        job.progress["failed"] += 1
        job.add_error(
            source=_url(result.source),
            language=result.language,
            message=result.message,
        )
        return
    if result.status in job.progress:
        job.progress[result.status] += 1
    if result.translation in job.translation:
        job.translation[result.translation] += 1


def _mark_failed(job, error):
    job_id = job.id
    for _attempt in range(MAX_CONFLICT_RETRIES):
        job.status = FAILED
        job.last_error = str(error)
        job.finished = now()
        try:
            transaction.commit()
            log.error("Copy job %s failed: %s", job_id, error)
            return job
        except ConflictError:
            transaction.abort()
            job = getUtility(ICopyJobQueue).get(job_id)
            if job is None:
                return None
    log.error("Could not mark copy job %s as failed", job_id)
    return None


def _finish(job, status):
    job_id = job.id
    for _attempt in range(MAX_CONFLICT_RETRIES):
        if status == DONE and job.cancel_requested:
            status = CANCELLED
        job.status = status
        job.finished = now()
        if status == DONE and not job.errors:
            # Clear the residue of a transient failure, but keep the last
            # per-object error for the panel's error summary.
            job.last_error = None
        try:
            transaction.commit()
            return job
        except ConflictError:
            transaction.abort()
            job = getUtility(ICopyJobQueue).get(job_id)
            if job is None:
                return None
    log.warning("Could not finish copy job %s", job_id)
    return None


def _resolve_context(portal, params):
    path = params["context_path"]
    return portal.getPhysicalRoot().unrestrictedTraverse(path)


def _become_user(portal, user_id):
    """Act as the configured user, or the site owner when none is set.

    The worker has no request, so it must pick a user explicitly to hold the
    permission needed to create translations. The site owner has that by
    default.
    """
    if not user_id:
        owner = portal.getOwner()
        if owner is not None:
            newSecurityManager(None, owner.__of__(portal.acl_users))
        return
    acl_users = portal.acl_users
    user = acl_users.getUserById(user_id) or acl_users.getUser(user_id)
    if user is None:
        log.warning("Worker user %r not found; running as the current user", user_id)
        return
    newSecurityManager(None, user.__of__(acl_users))


def _prune(settings):
    """Drop finished jobs past the configured retention limits."""
    getUtility(ICopyJobQueue).prune(
        retention_days=settings.job_retention_days,
        max_jobs=settings.max_jobs,
    )


def _write_heartbeat(portal):
    get_job_store(portal).worker_heartbeat = now()


def _url(obj):
    absolute_url = getattr(obj, "absolute_url", None)
    return absolute_url() if absolute_url is not None else ""


def main(app):
    """Entry point for ``bin/instance run``: process every Plone site's queue."""
    with exclusive_worker_lock() as acquired:
        if not acquired:
            return
        from plone.base.interfaces import IPloneSiteRoot

        sites = [obj for obj in app.objectValues() if IPloneSiteRoot.providedBy(obj)]
        for site in sites:
            process_pending_jobs(site)


def run(argv=None):
    """Entry point for the ``linguacopier-worker`` console script.

    Boots the Zope application from the instance's configuration file and drains
    every Plone site's queue, so the worker can be scheduled by command name
    without knowing where the package is installed::

        linguacopier-worker /path/to/instance/etc/zope.conf

    It delegates to :func:`Zope2.utilities.zconsole.runscript`, the same
    bootstrapping ``zconsole run`` uses; that re-executes this module as
    ``__main__`` with ``app`` bound, running the block below.
    """
    parser = argparse.ArgumentParser(
        prog="linguacopier-worker",
        description="Process queued cs.linguacopier background copy jobs.",
    )
    parser.add_argument("zopeconf", help="path to the instance's zope.conf")
    args = parser.parse_args(argv)

    from Zope2.utilities.zconsole import runscript

    runscript(args.zopeconf, __file__)


if __name__ == "__main__":
    main(app)  # noqa: F821  ``app`` is provided by ``bin/instance run``
