"""Pydantic-схемы для Local Demo MVP. Контракты ответов фиксируются здесь."""
from __future__ import annotations
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, StrictBool


class ApiRequest(BaseModel):
    """Fail closed on unknown inputs and normalize surrounding whitespace."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class SearchRequest(ApiRequest):
    question: str = Field(min_length=1, max_length=2_000)
    max_hits: int = Field(default=5, ge=1, le=10)


class Hit(BaseModel):
    id: str
    title: str
    confidence: str
    score: float
    match_reason: List[str] = Field(default_factory=list)
    source_type: str
    source_category: Optional[str] = None
    ref: str
    context_summary: str = ""
    related: List[str] = Field(default_factory=list)


class SearchResponse(BaseModel):
    query: str
    hits: List[Hit]


class AskRequest(ApiRequest):
    question: str = Field(min_length=1, max_length=2_000)
    version: Optional[str] = Field(default=None, min_length=1, max_length=64)
    # Optional model-specific extended generation mode. Runtime and quality vary
    # by configured model and hardware; this is not a chain-of-thought promise.
    deep: StrictBool = False


class Source(BaseModel):
    id: str
    title: str
    source_type: str
    source_category: Optional[str] = None
    synthetic: bool = False
    confidence: str
    ref: str
    relation: Literal["primary", "supporting", "lineage", "related", "inventory"] = "supporting"


class AnswerObject(BaseModel):
    answer: str
    sources: List[Source] = Field(default_factory=list)
    confidence: str
    confidence_marker: str
    version_notes: List[str] = Field(default_factory=list)
    risks: List[str] = Field(default_factory=list)
    clarify: List[str] = Field(default_factory=list)
    qa_checklist: List[str] = Field(default_factory=list)
    used_user_context: bool = False
    warnings: List[str] = Field(default_factory=list)
    # Прозрачная классификация запроса и выбранный маршрут retrieval.
    intent: Optional[str] = None
    retrieval_rationale: Optional[str] = None
    mode: Literal["deterministic", "deterministic_fallback", "llm"] = "deterministic"
    llm_model: Optional[str] = None


class HealthResponse(BaseModel):
    status: str
    service: str
    mode: str


class ConfidenceCounts(BaseModel):
    confirmed: int
    likely: int
    unverified: int
    documentation: int


class PublicKbMeta(BaseModel):
    total_cases: int
    records_count: int
    cases_count: int
    recipes_count: int
    confidence: ConfidenceCounts


class AvailabilityMeta(BaseModel):
    available: bool
    files_count: Optional[int] = None
    records_count: Optional[int] = None
    skills_count: Optional[int] = None


class KbMetaResponse(BaseModel):
    kb_ready: bool
    public_kb: PublicKbMeta
    pixbi_docs: AvailabilityMeta
    project_guidance: AvailabilityMeta
    skills: AvailabilityMeta
    llm: Dict[str, Any]
    synthetic_demo: bool
    runtime_dependencies: Dict[str, Any]
    warnings: List[str] = Field(default_factory=list)


class CaseListItem(BaseModel):
    id: str
    title: str
    confidence: str
    source_type: str
    classification: str
    topic: str
    origin: str
    has_code: bool
    legal_review: bool


class CaseListResponse(BaseModel):
    total: int
    returned: int
    offset: int
    cases: List[CaseListItem]


class CaseDetail(BaseModel):
    id: str
    title: str
    problem: Optional[str] = None
    solution: Optional[str] = None
    example: Optional[str] = None
    qv_analog: Optional[str] = None
    version_notes: Optional[str] = None
    confidence: str
    source_type: str
    source_category: Optional[str] = None
    ref: str
    extra: Dict[str, Any]
    context_summary: Optional[str] = None
    tags: List[str]
    affects_versions: List[str] = Field(default_factory=list)
    fixed_in_version: Optional[str] = None
    topic: str
    origin: str
    has_code: bool
    legal_review: bool


class ErrorResponse(BaseModel):
    error: str
    detail: Optional[str] = None
    id: Optional[str] = None
