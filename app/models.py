from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StrictStr


def database_text(value: str) -> str:
    if "\x00" in value:
        raise ValueError("NUL is not supported in document text")
    value.encode("utf-8")
    return value


def nonblank(value: str) -> str:
    if not value.strip():
        raise ValueError("ID must not be blank")
    return value


DocumentText = Annotated[StrictStr, AfterValidator(database_text)]
Identifier = Annotated[DocumentText, AfterValidator(nonblank)]
Revision = Annotated[int, Field(strict=True, gt=0)]


class EventFields(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: Identifier
    document_id: Identifier
    revision: Revision


class Upsert(EventFields):
    operation: Literal["upsert"]
    supplier: DocumentText
    visibility: Literal["operations", "finance"]
    excerpt: DocumentText


class Withdraw(EventFields):
    operation: Literal["withdraw"]


Event = Annotated[Upsert | Withdraw, Field(discriminator="operation")]
EventStatus = Literal["applied", "stale", "retry", "duplicate_revision"]


class EventResult(BaseModel):
    status: EventStatus


class ErrorResult(BaseModel):
    detail: str


class Question(BaseModel):
    model_config = ConfigDict(extra="forbid")

    supplier: DocumentText
    question: StrictStr


class Citation(BaseModel):
    document_id: str
    revision: int
    line: str


class Answered(BaseModel):
    status: Literal["answered"] = "answered"
    net_days: int
    citations: list[Citation]


class InsufficientEvidence(BaseModel):
    status: Literal["insufficient_evidence"] = "insufficient_evidence"


class ConflictingEvidence(BaseModel):
    status: Literal["conflicting_evidence"] = "conflicting_evidence"
    citations: list[Citation]


Answer = Answered | ConflictingEvidence | InsufficientEvidence
