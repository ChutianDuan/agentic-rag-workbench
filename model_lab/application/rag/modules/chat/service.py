import uuid

from application.rag.core.error_codes import ERR_SUBMISSION_REJECTED, TaskState
from application.rag.core.errors import AppError
from application.rag.core.logger import logger
from application.rag.modules.chat.validation import validate_chat_user_message
from application.rag.modules.tasks.repo import create_task_record
from application.rag.modules.tasks.submission import dispatch_task
from application.rag.tasks.chat_task import chat_task


def submit_chat_job(session_id, doc_id=None, user_message_id=None, top_k=3, doc_ids=None):
    session, _, _ = validate_chat_user_message(
        session_id=session_id,
        user_message_id=user_message_id,
    )
    if doc_id is not None or doc_ids:
        from application.rag.modules.retrieval.service import resolve_search_doc_ids

        resolve_search_doc_ids(doc_id=doc_id, doc_ids=doc_ids, user_id=session["user_id"])

    context = {
        "session_id": session_id,
        "doc_id": doc_id,
        "doc_ids": doc_ids or [],
        "user_message_id": user_message_id,
    }
    try:
        celery_task_id = str(uuid.uuid4())
        db_task_id = create_task_record(
            celery_task_id=celery_task_id,
            task_type="chat_generate",
            entity_type="session",
            entity_id=session_id,
            state=TaskState.PENDING,
            progress=0,
            meta={**context, "stage": "queued"},
        )
    except Exception as exc:
        logger.exception("failed to create chat task message_id=%s", user_message_id)
        raise AppError(
            ERR_SUBMISSION_REJECTED, "chat submission rejected", http_status=500, data={"message_id": user_message_id}
        ) from exc

    dispatch_task(
        chat_task,
        task_id=celery_task_id,
        kwargs={**context, "top_k": top_k},
        operation="chat",
        details={"message_id": user_message_id},
    )
    return {
        "db_task_id": db_task_id,
        "task_id": celery_task_id,
        "state": TaskState.PENDING,
        "status_url": f"/v1/tasks/{celery_task_id}",
    }
