from fastapi import APIRouter, Path, Query

from application.rag.modules.user.schemas import (
    CreateUserRequest,
    UserItem,
    UserListData,
)
from application.rag.modules.user.service import create_user, get_latest_users, get_user
from application.rag.shared.common import api_response
from application.rag.shared.schemas import ApiResponse

router = APIRouter(prefix="/internal/users", tags=["users"])


@router.post("", response_model=ApiResponse)
def create_user_api(req: CreateUserRequest):
    row = create_user(req.name)
    return api_response(UserItem(**row))


@router.get("/latest", response_model=ApiResponse)
def latest_users_api(limit: int = Query(5, ge=1, le=50)):
    rows = get_latest_users(limit)
    data = UserListData(
        count=len(rows),
        items=[UserItem(**row) for row in rows],
    )
    return api_response(data)


@router.get("/{user_id}", response_model=ApiResponse)
def user_by_id(user_id: int = Path(..., gt=0, le=2**63 - 1)):
    return api_response(UserItem(**get_user(user_id)))
