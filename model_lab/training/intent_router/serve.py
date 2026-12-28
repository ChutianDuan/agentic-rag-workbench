"""Single-worker local routing API."""

import argparse
import logging
import os
import socket
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, ConfigDict, StrictStr, field_validator

from application.rag.core.exception_handlers import register_exception_handlers
from application.rag.shared.schemas import ApiResponse

from . import DEFAULT_MODEL
from .core import Router

logger = logging.getLogger(__name__)


class RouteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: StrictStr

    @field_validator("text")
    @classmethod
    def not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("text must not be blank")
        return value


def create_app(
    model_path: Path = DEFAULT_MODEL, adapter_path: Path | None = None,
    device: str = "auto", router: Router | None = None,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.router = router
        if app.state.router is None:
            try:
                app.state.router = Router.load(model_path, adapter_path, device)
            except Exception:
                logger.exception("Routing model failed to load")
        yield

    app = FastAPI(title="Qwen intent router", lifespan=lifespan)
    register_exception_handlers(app)

    def engine() -> Router:
        router = getattr(app.state, "router", None)
        if router is None:
            raise HTTPException(503, "Routing model unavailable")
        return router

    @app.get("/health")
    def health() -> ApiResponse:
        engine()
        return ApiResponse(data={"status": "ok"})

    @app.post("/route")
    def route(request: RouteRequest) -> ApiResponse:
        model = engine()
        try:
            prediction = model.predict(request.text)
        except Exception:
            logger.exception("Routing inference failed")
            raise HTTPException(503, "Routing inference unavailable") from None
        return ApiResponse(data={"route": prediction.route})

    return app


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", type=Path, default=DEFAULT_MODEL)
    parser.add_argument("--adapter", type=Path)
    parser.add_argument("--device", choices=["auto", "cpu", "cuda:0"], default="auto")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8001)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    with socket.socket() as probe:
        probe.bind((args.host, args.port))
    import torch
    import uvicorn

    if args.device != "cpu" and torch.cuda.is_available():
        free, total = torch.cuda.mem_get_info(0)
        logger.info("Visible GPUs=%s; cuda:0 free=%.2f GiB / %.2f GiB",
                    os.environ.get("CUDA_VISIBLE_DEVICES", "unset"), free / 2**30, total / 2**30)
        if free < 2 * 2**30:
            raise RuntimeError("Less than 2 GiB free on cuda:0; refusing GPU startup")
    torch.set_num_threads(min(4, os.cpu_count() or 1))
    uvicorn.run(create_app(args.model, args.adapter, args.device), host=args.host, port=args.port, workers=1)


if __name__ == "__main__":
    main()
