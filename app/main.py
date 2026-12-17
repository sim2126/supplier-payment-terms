import logging
import os
import re
import secrets
from dataclasses import dataclass, field
from typing import Annotated, Literal

import psycopg
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app import store
from app.models import (
    Answer,
    Answered,
    Citation,
    ConflictingEvidence,
    ErrorResult,
    Event,
    EventResult,
    InsufficientEvidence,
    Question,
)

logger = logging.getLogger(__name__)
PAYMENT_LINE = re.compile(r"Payment terms: net ([0-9]+) days\.")
PAYMENT_QUESTION = "what are the payment terms?"


@dataclass(frozen=True)
class Identity:
    company: str
    role: Literal["feed", "operations", "finance"]


TOKEN_IDENTITIES = {
    "ALDER_FEED_TOKEN": Identity("alder", "feed"),
    "ALDER_OPERATIONS_TOKEN": Identity("alder", "operations"),
    "ALDER_FINANCE_TOKEN": Identity("alder", "finance"),
    "BIRCH_FEED_TOKEN": Identity("birch", "feed"),
    "BIRCH_OPERATIONS_TOKEN": Identity("birch", "operations"),
    "BIRCH_FINANCE_TOKEN": Identity("birch", "finance"),
}


@dataclass(frozen=True)
class Settings:
    database_url: str = field(repr=False)
    identities: dict[str, Identity] = field(repr=False)

    @classmethod
    def from_env(cls):
        database_url = os.environ.get("DATABASE_URL")
        if not database_url:
            raise RuntimeError("DATABASE_URL must be configured")
        identities = {}
        for name, identity in TOKEN_IDENTITIES.items():
            token = os.environ.get(name)
            if not token or not token.isascii() or any(char.isspace() for char in token):
                raise RuntimeError(f"{name} must be configured with an ASCII token")
            if token in identities:
                raise RuntimeError("Each identity needs a distinct token")
            identities[token] = identity
        return cls(database_url, identities)


def answer_from(excerpts) -> Answer:
    days = set()
    citations = []
    for document_id, revision, excerpt in excerpts:
        for line in excerpt.splitlines():
            match = PAYMENT_LINE.fullmatch(line)
            if match is None:
                continue
            try:
                value = int(match[1].lstrip("0") or "0")
            except ValueError:
                continue
            if value > 0:
                days.add(value)
                citations.append(Citation(document_id=document_id, revision=int(revision), line=line))
    if not citations:
        return InsufficientEvidence()
    if len(days) > 1:
        return ConflictingEvidence(citations=citations)
    return Answered(net_days=days.pop(), citations=citations)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings if settings is not None else Settings.from_env()
    app = FastAPI(title="Supplier Payment Terms", redoc_url=None)
    bearer = HTTPBearer(auto_error=False)
    request_errors = {
        401: {"model": ErrorResult, "description": "Missing or invalid credential"},
        403: {"model": ErrorResult, "description": "Credential cannot use this endpoint"},
        422: {"model": ErrorResult, "description": "Invalid request"},
        503: {"model": ErrorResult, "description": "Database unavailable"},
    }

    def authenticate(
        credential: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    ) -> Identity:
        if credential is not None:
            for token, identity in settings.identities.items():
                if secrets.compare_digest(token.encode("ascii"), credential.credentials.encode("utf-8")):
                    return identity
        raise HTTPException(401, "unauthorized", headers={"WWW-Authenticate": "Bearer"})

    @app.exception_handler(RequestValidationError)
    def invalid_request(_request: Request, _error: RequestValidationError):
        return JSONResponse({"detail": "invalid_request"}, status_code=422)

    @app.exception_handler(store.EventConflict)
    def event_conflict(_request: Request, error: store.EventConflict):
        return JSONResponse({"detail": str(error)}, status_code=409)

    @app.exception_handler(psycopg.Error)
    def database_error(_request: Request, error: psycopg.Error):
        logger.warning("Database request failed (%s)", error.sqlstate or "connection error")
        return JSONResponse({"detail": "database_unavailable"}, status_code=503)

    @app.get("/", include_in_schema=False)
    def root():
        return RedirectResponse("/docs")

    @app.get("/readyz", responses={503: {"description": "Database unavailable"}})
    def ready():
        try:
            available = store.is_ready(settings.database_url)
        except psycopg.Error:
            available = False
        if not available:
            return JSONResponse({"status": "unavailable"}, status_code=503)
        return {"status": "ready"}

    @app.post(
        "/events",
        responses={**request_errors, 409: {"model": ErrorResult, "description": "Event or revision conflict"}},
    )
    def ingest(event: Event, identity: Annotated[Identity, Depends(authenticate)]) -> EventResult:
        if identity.role != "feed":
            raise HTTPException(403, "forbidden")
        return EventResult(status=store.ingest(settings.database_url, identity.company, event))

    @app.post(
        "/answers",
        responses={**request_errors, 400: {"model": ErrorResult, "description": "Unsupported question"}},
    )
    def answer(query: Question, identity: Annotated[Identity, Depends(authenticate)]) -> Answer:
        if identity.role == "feed":
            raise HTTPException(403, "forbidden")
        if store.normalized(query.question) != PAYMENT_QUESTION:
            raise HTTPException(400, "unsupported_question")
        excerpts = store.visible_excerpts(
            settings.database_url, identity.company, query.supplier, identity.role == "finance"
        )
        return answer_from(excerpts)

    return app
