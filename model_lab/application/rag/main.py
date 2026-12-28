"""内部 API 组装入口：统一异常响应，注册薄路由；业务流程在 modules 和 agent 中实现。"""

from fastapi import FastAPI

from application.rag.api.v1.routers import register_routers
from application.rag.core.exception_handlers import register_exception_handlers

app = FastAPI(
    title="Python RAG",
    version="0.1.0",
    description="Internal Python service for ingest, retrieval and chat tasks.",
)

register_exception_handlers(app)
register_routers(app)
