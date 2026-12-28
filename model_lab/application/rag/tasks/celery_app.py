from celery import Celery
from application.rag.core.config import CELERY_BROKER_URL, CELERY_RESULT_BACKEND

celery_app = Celery(
    "application.rag",
    broker=CELERY_BROKER_URL,
    backend=CELERY_RESULT_BACKEND,
    include=[
        "application.rag.tasks.ping_task",
        "application.rag.tasks.index_tasks",
        "application.rag.tasks.chat_task",
        "application.rag.agent.memory.tasks",
    ],
)

celery_app.conf.update(
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    timezone="Asia/Taipei",
    enable_utc=False,
    task_track_started=True,
    result_expires=3600 * 24,
)
