# Luna suggestions for possible transcription errors

Date: 2026-11-28. Status: draft, awaiting approval. Size: small feature (one backend endpoint, the transcription card).

## Intent

When Jev flags a doctor sentence as a possible transcription error ("sigmoid colin"), the reviewer currently has to
work out and type what was said. Luna should propose the likely wording automatically; the reviewer stays the final
decider: accept Luna's guess, or say what was actually meant.

## Workflow (the user's)

1. A transcription card appears; Luna's suggestion loads into it automatically.
2. If the guess is right, the reviewer accepts it and the sentence is changed to it.
3. If it isn't, the reviewer types what the doctor meant.

## Goals

- One click to accept a correct suggestion; typing only when Luna is wrong.
- Luna may answer "looks correct as written", so false flags are quick to dismiss with **Yes**.
- The accepted or typed wording is what gets triaged and fact-checked (the existing `correct(text)` path).

## Non-goals / anti-goals

- Never apply a suggestion without the reviewer's click. Luna is a suggestion, not a correction.
- No rewriting of the stored transcript text (offsets, highlights and export stay valid). Anti-goal: a review where the
  original recorded wording is lost.
- No evidence-corpus lookup for suggestions: Luna guesses from the sentence and context only.

## Approaches

- **A. Automatic suggestion when the card appears (picked).** Ready when the reviewer opens the card; a few extra
  Luna calls per transcript (only flagged spans).
- B. On-demand "Ask Luna" button. Fewer calls, but a click and a wait on every correction.

The user picked A.

## Design

**Backend: `POST /triage/suggest`** (in `app/triage/`, reusing `app/check/llm.py::OpenAIResponsesClient`, model
`checker_model`):
- Request: `{turn_id, quote, context}` (context = up to 2 previous doctor turns, same shape and limits as `/check`).
- Response: `{suggestion: string, changed: bool, reason: string, model: string}`. `changed: false` means Luna thinks
  the sentence is correct as written (`suggestion` = the quote).
- Structured output; a suggestion is only `changed` when it differs from the quote. Errors use the existing
  `{detail, code}` shape with new `suggest_*` codes mapped in `lib/api.ts::messageFor`. Never log the quote/context.

**Frontend:**
- `useTranscriptReview.ts`: when a `transcription` span arrives, request a suggestion (at most 4 in flight, aborted on
  Clear / new import / Edit roles, like checks). Comment gains `lunaSuggestion: {text, changed, reason, model} | null` (`suggestion` is already the fact-check wording),
  `suggestionStatus: 'loading' | 'ready' | 'failed'`, and on answer `correctionSource: 'luna' | 'user'`.
- Card (`TranscriptionAnswer.vue`):
  - Loading: "Luna is suggesting a correction…" (Yes/No still usable).
  - `changed`: shows `Luna suggests: "<suggestion>"` with the reason, and buttons **Use suggestion** / **Yes, it's
    correct** / **No, type it**. The "What was said?" box opens prefilled with the suggestion, editable.
    **Use suggestion** submits it through the existing `correct(text)` path.
  - Not `changed`: "Luna thinks this is correct as written"; Yes / No as today.
  - Failed: the card works exactly as today, with a quiet "No suggestion available".
- Transcript view: once corrected, the highlighted sentence shows the corrected wording with the original struck
  through next to it (display only; stored text and offsets unchanged).
- Export: adds `luna_suggestion`, `luna_suggestion_changed`, `luna_suggestion_reason` and `correction_source`.
- `JEV_REVIEW_LABEL`: mention that possible transcription errors are also sent to OpenAI for a suggested correction.

**Tests:** backend endpoint with a fake LLM (shape, unchanged case, errors, no logging); composable (auto request,
abort, failure leaves the card usable, accept vs typed source); card component states; export fields.

## Left to the builder

Prompt wording; the exact strikethrough styling; whether the suggestion reason is shown in full or truncated.
