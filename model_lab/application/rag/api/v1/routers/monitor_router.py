from fastapi import APIRouter

from application.rag.modules.monitor.service import get_monitor_overview
from application.rag.shared.common import api_response
from application.rag.shared.schemas import ApiResponse


router = APIRouter(prefix="/internal/monitor", tags=["monitor"])


@router.get("/overview", response_model=ApiResponse)
def monitor_overview():
    return api_response(get_monitor_overview())
