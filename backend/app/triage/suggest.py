"""POST /triage/suggest: Luna's suggested wording for a sentence Jev flagged as a possible transcription error.

Luna never applies a correction: the frontend shows the suggestion and the reviewer decides. The quote and up to 2
previous doctor turns are sent to OpenAI (`store: false`); they, the suggestion and the key are never logged, only
exception type names are. Errors are {detail, code}.
"""

from __future__ import annotations

import logging
from collections.abc import Callable

from fastapi import APIRouter, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.check.llm import LLMAuthError, LLMRateLimited, LLMUpstreamError, OpenAIResponsesClient
from app.check.router import default_llm_factory
from app.check.schemas import MAX_CONTEXT_ITEMS, MAX_QUOTE_CHARS, ContextTurn
from app.config import Settings, get_settings
from app.errors import ApiError

logger = logging.getLogger("pathcite")

INVALID = "invalid_suggest_request"
UNAVAILABLE = "suggest_unavailable"
RATE_LIMITED = "suggest_rate_limited"
UPSTREAM = "suggest_upstream_error"

PREVIOUS_TURNS = 2
MAX_REASON_CHARS = 200

_ERRORS: list[tuple[type[Exception], int, str, str]] = [
    (LLMAuthError, 503, UNAVAILABLE, "The suggestion model is not configured or its key was rejected"),
    (LLMRateLimited, 429, RATE_LIMITED, "The suggestion model is rate-limited: try again shortly"),
    (LLMUpstreamError, 502, UPSTREAM, "The suggestion model did not return a usable answer"),
]

SUGGEST_SCHEMA = {
    "type": "object",
    "properties": {
        "suggestion": {"type": "string"},
        "changed": {"type": "boolean"},
        "reason": {"type": "string"},
    },
    "required": ["suggestion", "changed", "reason"],
    "additionalProperties": False,
}

SUGGEST_INSTRUCTIONS = """\
The flagged sentence below came from speech-to-text in a doctor-patient conversation about cancer, and was flagged \
as possibly mis-transcribed. Return the most likely intended sentence, changing as few words as possible. Typical \
errors are misheard medical terms (e.g. "breast low" -> "Breslow", "glee son" -> "Gleason"). Keep everything else \
verbatim: wording, punctuation and capitalisation. The previous doctor turns are context only; never copy from them \
or correct them.

If the sentence already reads correctly, return it unchanged with changed: false.

reason: one short line naming the change, such as "colin → colon" (or why nothing changed)."""


class SuggestRequest(BaseModel):
    turn_id: str = Field(description="The doctor turn the sentence came from (echoed by the frontend, not used here).")
    quote: str = Field(
        min_length=1, max_length=MAX_QUOTE_CHARS, description="The flagged sentence. Must not be blank."
    )
    context: list[ContextTurn] = Field(
        default_factory=list,
        max_length=MAX_CONTEXT_ITEMS,
        description="Previous doctor turns, oldest first. Only the last 2 are used.",
    )


class SuggestResponse(BaseModel):
    suggestion: str = Field(description="The likely intended sentence; the quote itself when unchanged.")
    changed: bool = Field(description="False when Luna thinks the sentence reads correctly as written.")
    reason: str = Field(description="One short line, e.g. 'colin → colon' (at most 200 characters).")
    model: str


class _LunaAnswer(BaseModel):
    model_config = ConfigDict(strict=True)

    suggestion: str
    changed: bool
    reason: str


class _SuggestRoute(APIRoute):
    """Report body validation failures as invalid_suggest_request instead of the generic invalid_request."""

    def get_route_handler(self) -> Callable:
        handler = super().get_route_handler()

        async def wrapped(request: Request):
            try:
                return await handler(request)
            except RequestValidationError as exc:
                # Field locations only: pydantic's error entries also carry the input (the quote).
                fields = ", ".join(".".join(str(x) for x in e["loc"][1:]) or "body" for e in exc.errors())
                raise ApiError(422, INVALID, f"Invalid suggest request: {fields}") from None

        return wrapped


router = APIRouter(route_class=_SuggestRoute)


def _settings(request: Request) -> Settings:
    return getattr(request.app.state, "settings", None) or get_settings()


def _factory(request: Request) -> Callable[[Settings], OpenAIResponsesClient]:
    return getattr(request.app.state, "suggest_llm_factory", None) or default_llm_factory


def _api_error(exc: Exception) -> ApiError:
    for cls, status, code, detail in _ERRORS:
        if isinstance(exc, cls):
            logger.warning("Transcription suggestion failed: %s", type(exc).__name__)
            return ApiError(status, code, detail)
    logger.error("Unexpected transcription suggestion error: %s", type(exc).__name__)
    return ApiError(502, UPSTREAM, "The suggestion model did not return a usable answer")


def _input(quote: str, context: list[str]) -> str:
    parts = []
    if context:
        parts.append("Previous doctor turns (context only):")
        parts.extend(f"- {turn}" for turn in context)
        parts.append("")
    parts.append("Flagged sentence:")
    parts.append(quote)
    return "\n".join(parts)


def _same(a: str, b: str) -> bool:
    return a.strip().casefold() == b.strip().casefold()


@router.post(
    "/triage/suggest",
    response_model=SuggestResponse,
    summary="Suggest the intended wording for a possible transcription error",
    description=(
        "GPT-6 Luna (OpenAI) returns the most likely intended sentence for one doctor sentence flagged as a possible "
        "transcription error, changing as few words as possible. `changed` is false (and `suggestion` is the quote) "
        "when it reads correctly. The suggestion is never applied here: the reviewer decides. The sentence and up to "
        "2 previous doctor turns are sent to OpenAI; nothing is stored or logged. Research use only: not a medical "
        "device."
    ),
)
async def suggest(request: Request, body: SuggestRequest) -> SuggestResponse:
    if not body.quote.strip():
        raise ApiError(422, INVALID, "Invalid suggest request: quote is blank")
    settings = _settings(request)
    quote = body.quote
    try:
        async with _factory(request)(settings) as llm:
            data, _ = await llm.structured(
                instructions=SUGGEST_INSTRUCTIONS,
                input=_input(quote.strip(), body.context[-PREVIOUS_TURNS:]),
                schema=SUGGEST_SCHEMA,
                name="transcription_suggestion",
            )
            model = getattr(llm, "model", None) or settings.checker_model
        answer = _LunaAnswer.model_validate(data)
    except ValidationError:
        logger.warning("Transcription suggestion failed: malformed answer")
        raise ApiError(502, UPSTREAM, "The suggestion model did not return a usable answer") from None
    except Exception as exc:  # noqa: BLE001 - mapped to {detail, code}; only the type is logged
        raise _api_error(exc) from None

    suggestion = answer.suggestion.strip()
    # An over-long answer (e.g. copied context) can't be re-triaged as one sentence: treat it as no suggestion.
    changed = (
        answer.changed and bool(suggestion) and len(suggestion) <= MAX_QUOTE_CHARS and not _same(suggestion, quote)
    )
    return SuggestResponse(
        suggestion=suggestion if changed else quote,
        changed=changed,
        reason=answer.reason.strip()[:MAX_REASON_CHARS],
        model=model,
    )
