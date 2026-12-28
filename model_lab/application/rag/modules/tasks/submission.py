"""Publish a recorded task once and retain its identity if the broker reply is lost."""

from application.rag.core.errors import AppError
from application.rag.core.logger import logger
from application.rag.modules.tasks.repo import mark_submission_unconfirmed


def dispatch_task(task, *, task_id: str, kwargs: dict, operation: str, details: dict) -> None:
    try:
        task.apply_async(kwargs=kwargs, task_id=task_id, retry=False)
    except Exception as exc:
        logger.exception("%s submission unconfirmed task_id=%s", operation, task_id)
        try:
            mark_submission_unconfirmed(task_id)
        except Exception:
            logger.exception("failed to record unconfirmed submission task_id=%s", task_id)
        raise AppError(
            502,
            f"{operation} submission unconfirmed; check the task list",
            http_status=502,
            data={**details, "task_id": task_id},
        ) from exc
