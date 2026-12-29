"""
What the running request is doing right now, for the website's progress bar.
Kept in memory: one small entry per job, only the latest few.
"""
import contextvars
from collections import OrderedDict

_job = contextvars.ContextVar("job", default=None)
_jobs: "OrderedDict[str, dict]" = OrderedDict()


def start(job_id):
    _job.set(job_id if job_id and len(job_id) <= 64 else None)


def step(stage, done=None, total=None):
    job = _job.get()
    if not job:
        return
    entry = {**_jobs.get(job, {}), "stage": stage}
    if total:
        entry.update(done=done, total=total)
    _jobs[job] = entry
    while len(_jobs) > 50:
        _jobs.popitem(last=False)


def read(job_id):
    return _jobs.get(job_id, {})
