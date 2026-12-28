from typing import Annotated

from pydantic import BaseModel, StringConstraints


class CreateUserRequest(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]


class UserItem(BaseModel):
    id: int
    name: str
    created_at: str


class UserListData(BaseModel):
    count: int
    items: list[UserItem]
