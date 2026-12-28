from typing import Any, Dict, List, Optional
from application.rag.core.config import RETRIEVAL_RERANK_TOP_K

from pydantic import BaseModel, Field, NonNegativeInt, PositiveInt, field_validator

from application.rag.shared.schemas import ApiResponse
from application.rag.shared.validators import normalize_positive_int_list


class SearchRequest(BaseModel):
    doc_id: Optional[int] = Field(default=None, gt=0)
    doc_ids: Optional[List[int]] = Field(default=None, min_length=1, max_length=100)
    user_id: Optional[int] = Field(default=None, gt=0)
    query: str = Field(..., min_length=1)
    top_k: int = Field(RETRIEVAL_RERANK_TOP_K, ge=1, le=100)
    relevant_chunk_ids: Optional[List[PositiveInt]] = None
    relevant_chunk_indexes: Optional[List[NonNegativeInt]] = None

    @field_validator("doc_ids")
    @classmethod
    def validate_doc_ids(cls, value):
        return normalize_positive_int_list(value, "doc_ids")


class CleanupLanceDBOrphansRequest(BaseModel):
    dry_run: bool = True
    limit: int = Field(100000, ge=1, le=1000000)


class LanceDBBackupRequest(BaseModel):
    backup_dir: Optional[str] = None
    label: Optional[str] = Field(default=None, max_length=80)


class LanceDBRestoreRequest(BaseModel):
    backup_path: str = Field(..., min_length=1)
    overwrite: bool = False


class SearchHit(BaseModel):
    doc_id: int
    chunk_id: int
    chunk_index: int
    rank: Optional[int] = None
    score: float
    lancedb_score: Optional[float] = None
    lancedb_distance: Optional[float] = None
    rerank_score: Optional[float] = None
    lancedb_rank: Optional[int] = None
    original_rank: Optional[int] = None
    content: str
    snippet: str


class SearchMetrics(BaseModel):
    embedding_ms: int | None = None
    lancedb_ms: int | None = None
    rerank_ms: int | None = None
    retrieval_ms: int | None = None
    candidate_top_k: int | None = None
    final_top_k: int | None = None
    recall_provider: Optional[str] = None
    candidate_count: Optional[int] = None
    lancedb_candidate_count: Optional[int] = None
    mysql_hydrated_candidate_count: Optional[int] = None
    rerank: Optional[Dict[str, Any]] = None
    recall_at_k: float | None = None
    mrr: float | None = None
    ndcg: float | None = None
    relevant_count: int | None = None
    relevant_hit_count: int | None = None


class SearchResponseData(BaseModel):
    doc_id: Optional[int] = None
    doc_ids: List[int] = Field(default_factory=list)
    doc_count: int = 0
    query: str
    top_k: int
    candidate_top_k: Optional[int] = None
    hits: List[SearchHit]
    metrics: SearchMetrics | None = None


class SearchResponse(ApiResponse):
    data: SearchResponseData


class RetrievedChunk(BaseModel):
    rank: int
    content: str
    doc_id: int
    chunk_id: Optional[int] = None
    chunk_index: Optional[int] = None
    score: Optional[float] = None
    lancedb_score: Optional[float] = None
    lancedb_distance: Optional[float] = None
    rerank_score: Optional[float] = None
    lancedb_rank: Optional[int] = None
    original_rank: Optional[int] = None


class PromptBuildResult(BaseModel):
    system_instruction: str
    user_prompt: str
    context_text: str
    context_count: int
    mode: str
