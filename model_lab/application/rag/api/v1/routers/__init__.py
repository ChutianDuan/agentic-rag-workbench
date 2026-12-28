from importlib import import_module

from fastapi import FastAPI


ROUTER_MODULES = (
    "application.rag.api.v1.routers.health_router",
    "application.rag.api.v1.routers.agent_router",
    "application.rag.api.v1.routers.task_router",
    "application.rag.api.v1.routers.chat_router",
    "application.rag.api.v1.routers.document_router",
    "application.rag.api.v1.routers.users_router",
    "application.rag.api.v1.routers.retrieval_router",
    "application.rag.api.v1.routers.session_router",
    "application.rag.api.v1.routers.chat_stream_router",
    "application.rag.api.v1.routers.monitor_router",
)


def register_routers(app: FastAPI) -> None:
    for module_name in ROUTER_MODULES:
        module = import_module(module_name)
        app.include_router(module.router)
