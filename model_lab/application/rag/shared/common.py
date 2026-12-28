from typing import Any, Dict

from application.rag.core.error_codes import OK
from application.rag.shared.schemas import ApiResponse


def api_response(
    data: Any = None,
    message: str = "ok",
    code: int = OK,
) -> Dict[str, Any]:
    return {
        "code": code,
        "message": message,
        "data": data,
    }


__all__ = [
    "ApiResponse",
    "api_response",
]
