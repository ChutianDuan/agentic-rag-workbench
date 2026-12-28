"""Persist business progress before publishing optional Celery events."""

from application.rag.core.error_codes import TaskState
from application.rag.core.logger import logger
from application.rag.modules.tasks.repo import update_task_record


def emit_progress(
    celery_task_id: str | None,
    state: str,
    progress: int,
    meta: dict,
    progress_callback=None,
    error: str | None = None,
) -> None:
    if celery_task_id:
        update_task_record(
            celery_task_id=celery_task_id,
            state=state,
            progress=progress,
            meta=meta,
            error=error,
        )

    if progress_callback and state != TaskState.FAILURE:
        try:
            progress_callback(state=state, meta=dict(meta or {}, progress=progress))
        except Exception:
            logger.exception("progress callback failed for task %s", celery_task_id)
