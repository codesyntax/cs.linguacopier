"""Site Setup control panels for the content copier.

Two configlets: a settings form backed by the registry, and a read-and-manage
view of the background copy jobs.
"""

from cs.linguacopier import _
from cs.linguacopier.interfaces import ICopyJobQueue
from cs.linguacopier.interfaces import ILinguacopierSettings
from cs.linguacopier.jobs import CANCELLED
from cs.linguacopier.jobs import completed_units
from cs.linguacopier.jobs import DONE
from cs.linguacopier.jobs import FAILED
from cs.linguacopier.jobs import get_job_store
from cs.linguacopier.jobs import progress_percent as job_progress_percent
from cs.linguacopier.jobs import QUEUED
from cs.linguacopier.jobs import RUNNING
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from plone import api
from plone.app.registry.browser.controlpanel import ControlPanelFormWrapper
from plone.app.registry.browser.controlpanel import RegistryEditForm
from plone.z3cform import layout
from Products.Five.browser import BrowserView
from Products.Five.browser.pagetemplatefile import ViewPageTemplateFile
from urllib.parse import urlencode
from zope.component import getUtility

#: How long without a heartbeat before the worker is considered stalled.
HEARTBEAT_MAX_AGE = timedelta(minutes=10)


class LinguacopierSettingsForm(RegistryEditForm):
    schema = ILinguacopierSettings
    schema_prefix = "cs.linguacopier"
    label = _("Content copier")
    description = _("Configure the content copier and how its background jobs are run.")


LinguacopierSettingsView = layout.wrap_form(
    LinguacopierSettingsForm, ControlPanelFormWrapper
)


class JobsView(BrowserView):
    index = ViewPageTemplateFile("jobs.pt")

    def __call__(self):
        self.update()
        return self.index()

    def update(self):
        # Actions are state-changing, so only accept them over POST (which
        # plone.protect guards with the authenticator token).
        if self.request.method == "POST":
            action = self.request.form.get("action")
            job_id = self.request.form.get("job_id")
            if action and job_id:
                self._act(action, job_id)
        # Keep refreshing while work is in progress, but stop once the worker
        # has gone quiet, so a stalled queue does not reload forever.
        if not self.heartbeat_is_stale and any(
            job.status in (QUEUED, RUNNING) for job in self.jobs
        ):
            self.request.response.setHeader("Refresh", "10")

    def _act(self, action, job_id):
        queue = getUtility(ICopyJobQueue)
        if action == "cancel":
            if queue.cancel(job_id) is None:
                api.portal.show_message(_("No such job."), self.request, type="error")
            else:
                api.portal.show_message(_("Job cancelled."), self.request, type="info")
        elif action == "retry":
            job = queue.retry(job_id)
            if job is None:
                api.portal.show_message(_("No such job."), self.request, type="error")
            elif job.status == QUEUED:
                api.portal.show_message(
                    _("Job queued again."), self.request, type="info"
                )
            else:
                api.portal.show_message(
                    _("The job cannot be retried."), self.request, type="warning"
                )
        elif action == "delete":
            if queue.delete(job_id):
                api.portal.show_message(_("Job deleted."), self.request, type="info")
            else:
                api.portal.show_message(
                    _("The job cannot be deleted."), self.request, type="error"
                )

    @property
    def jobs(self):
        return getUtility(ICopyJobQueue).all()

    def requested_by(self, job):
        """Display data for the user who requested ``job``."""
        userid = job.requested_by
        if not userid:
            return {"userid": "", "fullname": "", "url": ""}
        member = api.user.get(userid=userid)
        fullname = member.getProperty("fullname") if member is not None else None
        return {
            "userid": userid,
            "fullname": fullname or userid,
            "url": "{}/@@user-information?{}".format(
                api.portal.get().absolute_url(),
                urlencode({"userid": userid}),
            ),
        }

    @property
    def csrf_token(self):
        return self.context.restrictedTraverse("@@authenticator").token()

    @property
    def heartbeat(self):
        return get_job_store(self.context).worker_heartbeat

    @property
    def heartbeat_is_stale(self):
        heartbeat = self.heartbeat
        if heartbeat is None:
            return True
        return datetime.now(timezone.utc) - heartbeat > HEARTBEAT_MAX_AGE

    @staticmethod
    def format_time(value):
        return value.strftime("%Y-%m-%d %H:%M") if value else ""

    def status_label(self, status):
        return {
            QUEUED: _("Queued"),
            RUNNING: _("Running"),
            DONE: _("Done"),
            FAILED: _("Failed"),
            CANCELLED: _("Cancelled"),
        }.get(status, status)

    def progress_percent(self, job):
        return job_progress_percent(job)

    def completed_units(self, job):
        return completed_units(job)

    def progress_tooltip(self, job):
        """Diagnostic breakdown shown as the Progress cell's tooltip."""
        progress = job.progress
        done = completed_units(job)
        parts = [
            f"Created: {progress.get('created', 0)}",
            f"Updated: {progress.get('updated', 0)}",
            f"Skipped: {progress.get('skipped', 0)}",
            f"Failed: {progress.get('failed', 0)}",
        ]
        redundant = max(0, progress.get("processed", 0) - done)
        if redundant:
            parts.append(f"Redundant attempts: {redundant}")
        conflicts = progress.get("conflicts", 0)
        if conflicts:
            parts.append(f"Database conflicts retried: {conflicts}")
        return " · ".join(parts)
