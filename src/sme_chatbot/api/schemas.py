"""Pydantic request/response models for the chat API.

Shapes are frozen by ``docs/specs/2026-07-02-backend-split-and-docsvc-ingestion-plan.md``
§4.1 — do not change field names/types here without re-checking that section.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator

# Largest ``scope.machines`` accepted. Well below the ~32k SQL parameters at which
# Chroma rejects a ``$in`` filter; a 10k-serial filter costs ~25 ms per query.
MAX_SCOPE_MACHINES = 10_000

# Limits on the text of one request, all of which goes to the LLM on every call of the turn.
# Far above real use: 20,000 characters are about 8 pages, 400,000 about 100k tokens.
MAX_MESSAGE_CHARS = 20_000
MAX_HISTORY_MESSAGES = 500
MAX_HISTORY_CHARS = 400_000
# The whole body, checked before it is parsed or the caller authenticated. It leaves room for
# a request at every limit above, even with each character escaped as ``\uXXXX`` (6 bytes).
MAX_BODY_BYTES = 4 * 1024 * 1024


class ChatMessage(BaseModel):
    """One turn of prior conversation history."""

    role: Literal["user", "assistant"]
    content: str


class ChatScope(BaseModel):
    """What the caller may see, set by the trusted client that calls the backend.

    ``machines`` are the serial numbers of the machines the end user may see.
    Retrieval in the ``documents`` domain keeps only chunks whose ``serial``
    tag equals one of them, ignoring case and nothing else; an empty list
    matches no document. Additive to the §4.1 shape.

    At most ``MAX_SCOPE_MACHINES`` entries, else ``422``: each serial is one
    SQL parameter in Chroma's ``$in`` filter and the lexical pre-filter, and
    Chroma fails the whole query past ~32k of them ("too many SQL variables").
    """

    machines: list[str] = Field(max_length=MAX_SCOPE_MACHINES)


class ChatRequest(BaseModel):
    """``POST /chat/message`` request body.

    A ``message`` or ``history`` over its limit is a ``422``, never cut short: the caller
    knows better than the backend which turns to drop.
    """

    domain: str
    message: str = Field(max_length=MAX_MESSAGE_CHARS)
    history: list[ChatMessage] = Field(default_factory=list, max_length=MAX_HISTORY_MESSAGES)
    stream: bool = True
    scope: ChatScope | None = None

    @field_validator("history")
    @classmethod
    def _limit_history_text(cls, history: list[ChatMessage]) -> list[ChatMessage]:
        if sum(len(turn.content) for turn in history) > MAX_HISTORY_CHARS:
            raise ValueError(f"history should have at most {MAX_HISTORY_CHARS} characters in total")
        return history


class Citation(BaseModel):
    """A single source reference, mirroring ``core.events.Citation``.

    ``filename``/``repository`` were added later; they are additive to
    the §4.1 shape, so existing clients that only read ``source`` keep working
    (``source`` now always carries the document name, never its network share).
    """

    source: str | None = None
    page: int | None = None
    document_id: str | None = None
    distance: float | None = None
    filename: str | None = None
    repository: str | None = None


class ChatResponse(BaseModel):
    """Non-streaming response body — same fields as the ``done`` SSE event."""

    content: str
    citations: list[Citation] = Field(default_factory=list)
    usage: dict = Field(default_factory=dict)
