# Luna Transcription Suggestions Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** When Jev flags a possible transcription error, Luna automatically suggests what was probably said; the reviewer accepts it or types what was meant.

**Architecture:** New backend endpoint `POST /triage/suggest` (Luna via the existing `OpenAIResponsesClient.structured`). The frontend requests a suggestion for every `transcription` comment as it arrives, stores it on the comment, and the card offers "Use suggestion" (submits through the existing `correctTranscription` path) or a prefilled "What was said?" box. Corrections are shown in the transcript as display only; stored text never changes.

**Tech Stack:** FastAPI + pydantic, httpx (OpenAI Responses API), pytest; Vue 3 + TS, vitest.

**Spec:** `docs/superpowers/specs/2026-11-28-transcription-suggestion-design.md`

## Global Constraints

- Luna never applies a correction itself: every change needs the reviewer's click.
- The stored transcript text and comment offsets never change (`TranscriptView` corrections are display only).
- Never log the quote, context or suggestion; errors are `{detail, code}`; only the exception type is logged.
- Model: `settings.checker_model` via `OpenAIResponsesClient` (same as the claim checker).
- Request limits reuse `app/check/schemas.py`: `MAX_QUOTE_CHARS` 2000, context items ≤ `MAX_CONTEXT_ITEMS`, each ≤ `MAX_CONTEXT_CHARS`; only the last 2 context turns are used.
- At most 4 suggestion requests in flight; queued ones abort without starting.
- A failed suggestion never blocks the card: Yes / No / typed correction work exactly as today.
- Label (`lib/review.ts::JEV_REVIEW_LABEL`) becomes exactly: `'Triage by Jev (TypeSafe). Claims are checked against NICE/PubMed/WikiDoc with OpenAI and Jev. Possible transcription errors get a suggested correction from OpenAI.'`
- Research use only: keep the existing disclaimers.

## Review Focus

1. Luna returns `changed: true` with a suggestion equal to the quote (case/whitespace aside) → treated as unchanged ("correct as written"). Test in Task 1.
2. A suggestion arrives after the reviewer already answered the card → stored for the export but the card's answer is not changed. Test in Task 3.
3. Clear / new import / Edit roles while suggestions are in flight → all aborted, no late writes into the new review. Test in Task 3.
4. Reviewer edits the prefilled text before submitting → `correctionSource` is `'user'`; submitting it unedited (or via "Use suggestion") → `'luna'`. Test in Task 3.
5. Suggestion request fails or times out → card shows "No suggestion available" and still works. Tests in Tasks 3 and 4.

---

### Task 1: Backend `POST /triage/suggest`

**Files:**
- Create: `backend/app/triage/suggest.py` (schemas, prompt, router)
- Modify: `backend/app/main.py` (register router next to `triage_router`), `backend/app/errors.py` (new codes, if codes live there)
- Test: `backend/tests/test_triage_suggest.py`
- Docs: `backend/README.md` (endpoint + error codes table)

**Interfaces:**
- Produces HTTP: `POST /triage/suggest` body `{turn_id: str, quote: str (1..2000), context: list[str] (≤50 items, each ≤5000)}` → 200 `{suggestion: str, changed: bool, reason: str, model: str}`.
- Errors: 422 `invalid_suggest_request` (blank/too long), 503 `suggest_unavailable` (no key / key rejected, `LLMAuthError`), 429 `suggest_rate_limited` (`LLMRateLimited`), 502 `suggest_upstream_error` (`LLMUpstreamError`, malformed answer).
- Test hook: `app.state.suggest_llm_factory: Callable[[Settings], OpenAIResponsesClient-like]`, default `app.check.router.default_llm_factory`.

- [ ] **Step 1: Write failing tests** with a fake LLM whose `structured(...)` returns a dict:
  - `test_returns_luna_suggestion`: fake returns `{"suggestion": "The growth in your sigmoid colon is small.", "changed": true, "reason": "colin → colon"}` for quote `"The growth in your sigmoid colin is small."` → 200, same fields, `model` = fake's model.
  - `test_unchanged_when_suggestion_equals_quote`: fake returns `changed: true` and suggestion `" the growth in your sigmoid colon is small. "` for quote `"The growth in your sigmoid colon is small."` → `changed is False`, `suggestion == quote`.
  - `test_changed_false_returns_quote`: fake returns `changed: false`, any suggestion → `suggestion == quote`.
  - `test_only_last_two_context_turns_sent`: context `["a", "b", "c"]` → the `input` passed to `structured` contains `b` and `c`, not `a`.
  - `test_blank_or_too_long_quote_is_422` (`code == "invalid_suggest_request"`), no LLM call made.
  - `test_error_mapping`: fake raising `LLMAuthError` → 503 `suggest_unavailable`; `LLMRateLimited` → 429 `suggest_rate_limited`; `LLMUpstreamError` → 502 `suggest_upstream_error`; fake returning a dict missing `suggestion` → 502 `suggest_upstream_error`.
  - `test_nothing_sensitive_logged`: with `caplog` at DEBUG, run a success and an error; the quote and context strings appear in no log record.
- [ ] **Step 2: Run** `cd backend && .venv/bin/pytest tests/test_triage_suggest.py -q` → FAIL (404 / import error).
- [ ] **Step 3: Implement** `suggest.py`: `SuggestRequest`, `SuggestResponse` pydantic models; `SUGGEST_SCHEMA` (strict JSON schema: `suggestion` string, `changed` boolean, `reason` string, all required, no extra props); `SUGGEST_INSTRUCTIONS` (Luna: the sentence came from speech-to-text in a doctor–patient conversation about cancer and was flagged as possibly mis-transcribed; return the most likely intended sentence changing as few words as possible, typically misheard medical terms (e.g. "breast low" → "Breslow", "glee son" → "Gleason"); keep everything else verbatim; if it reads correctly, return it unchanged with `changed: false`; `reason` is one short line such as "colin → colon"); input = the 2 previous doctor turns labelled as context, then the flagged sentence. Normalise: `changed = changed and casefold(strip(suggestion)) != casefold(strip(quote))`; if not changed, `suggestion = quote`. Truncate `reason` to 200 chars. Use the `{detail, code}` `ApiError` as `app/triage/router.py` does.
- [ ] **Step 4: Run** the test file → PASS; then `cd backend && .venv/bin/pytest -q` → all pass.
- [ ] **Step 5: Commit** `git add backend/app/triage/suggest.py backend/app/main.py backend/app/errors.py backend/tests/test_triage_suggest.py backend/README.md && git commit -m "Add POST /triage/suggest: Luna's suggested correction for a possible transcription error"`

### Task 2: Frontend suggestion client

**Files:**
- Create: `frontend/src/lib/transcriptionSuggester.ts`
- Modify: `frontend/src/lib/api.ts` (`messageFor` entries for the four `suggest_*`/`invalid_suggest_request` codes)
- Test: `frontend/src/lib/transcriptionSuggester.test.ts`

**Interfaces:**
- Consumes: Task 1's HTTP contract; `API_BASE`, `PredictError`, `messageFor` from `lib/api.ts`.
- Produces:
  - `export interface TranscriptionSuggestion { text: string; changed: boolean; reason: string; model: string }`
  - `export type TranscriptionSuggester = (req: { turn_id: string; quote: string; context: string[] }, signal: AbortSignal) => Promise<TranscriptionSuggestion>`
  - `export function createHttpSuggester(opts?: { fetchImpl?: typeof fetch; maxInFlight?: number }): TranscriptionSuggester` (POST `${API_BASE}/triage/suggest`, at most `maxInFlight` (default `MAX_CONCURRENT_SUGGESTIONS = 4`) in flight, queued calls whose signal aborts reject with an AbortError without fetching)
  - `export const defaultSuggester: TranscriptionSuggester`
  - `export function parseSuggestion(v: unknown): TranscriptionSuggestion | null`

- [ ] **Step 1: Write failing tests**: posts the body to `/api/triage/suggest`; maps `suggestion` → `text`; error JSON `{code: "suggest_rate_limited"}` rejects with `PredictError` whose message is `messageFor`'s; malformed JSON rejects with `PredictError`; 5 concurrent calls → only 4 fetches start until one settles; a queued call aborted before start never calls fetch; `parseSuggestion` rejects missing/wrong-typed fields.
- [ ] **Step 2: Run** `cd frontend && npx vitest run src/lib/transcriptionSuggester.test.ts` → FAIL.
- [ ] **Step 3: Implement** following `lib/claimChecker.ts::createHttpClaimChecker` (same limiter and error handling pattern).
- [ ] **Step 4: Run** the test file → PASS; `npm run type-check` → clean.
- [ ] **Step 5: Commit** `git add frontend/src/lib/transcriptionSuggester* frontend/src/lib/api.ts && git commit -m "Add the transcription suggestion client"`

### Task 3: Review state — request, store, accept, abort, export

**Files:**
- Modify: `frontend/src/composables/useTranscriptReview.ts`
- Test: `frontend/src/composables/useTranscriptReview.suggest.test.ts` (new file; existing tests must keep passing)

**Interfaces:**
- Consumes: Task 2's `TranscriptionSuggester`, `TranscriptionSuggestion`, `defaultSuggester`.
- Produces (used by Tasks 4–5):
  - `UseTranscriptReviewOptions.suggester?: TranscriptionSuggester` (default `defaultSuggester`)
  - `ReviewThread` gains `lunaSuggestion: TranscriptionSuggestion | null` (`suggestion` is already the fact-check comment's string field), `suggestionStatus: 'loading' | 'ready' | 'failed' | null` (null for non-transcription comments), `correctionSource: 'luna' | 'user' | null`; all added to `EMPTY_TRIAGE_STATE` as null.
  - `correctTranscription(id, text)` unchanged signature; sets `correctionSource = 'luna'` when `text.trim() === lunaSuggestion.text.trim()` and `lunaSuggestion.changed`, else `'user'`.
  - `acceptSuggestion(id: string): Promise<void>` → `correctTranscription(id, lunaSuggestion.text)`; no-op unless the suggestion is `ready` and `changed`.
  - Export comment keeps its existing `suggestion` (fact-check wording) and gains `luna_suggestion: string | null`, `luna_suggestion_changed: boolean | null`, `luna_suggestion_reason: string | null`, `correction_source: 'luna' | 'user' | null`.

- [ ] **Step 1: Write failing tests** (fake suggester with controllable promises, stub source emitting one `transcription` comment):
  - comment arrives → suggester called once with `{turn_id, quote, context: previousDoctorTurns}`, `suggestionStatus === 'loading'`, then `'ready'` with the suggestion stored.
  - suggester rejects → `'failed'`, `confirmTranscription` and `correctTranscription` still work.
  - `acceptSuggestion` → triager called with the suggestion text; `correction === suggestion.text`, `correctionSource === 'luna'`.
  - typed text different from suggestion → `correctionSource === 'user'`; same text → `'luna'`.
  - suggestion resolving after `confirmTranscription` → stored, `confirmed` stays `true`, status unchanged.
  - `reset()` (and `start()` of a new review) while loading → signal aborted; a late resolve does not write into any comment.
  - claim comments never call the suggester.
  - export contains the four new `luna_suggestion*`/`correction_source` fields with the stored values (nulls when no suggestion).
- [ ] **Step 2: Run** `cd frontend && npx vitest run src/composables/useTranscriptReview.suggest.test.ts` → FAIL.
- [ ] **Step 3: Implement**: start the request in `apply()`'s `'comment'` case when `event.comment.verdict === 'transcription'`; keep controllers in a `suggestionControllers` map aborted by `reset()`/`start()` like `correctionControllers`; settle only if the controller is still current.
- [ ] **Step 4: Run** the new file and `npx vitest run src/composables` → PASS; `npm run type-check` → clean.
- [ ] **Step 5: Commit** `git add frontend/src/composables && git commit -m "Request Luna suggestions for transcription comments and track accepted corrections"`

### Task 4: Transcription card UI and label

**Files:**
- Modify: `frontend/src/components/TranscriptionAnswer.vue`, `frontend/src/components/CommentCard.vue` (pass `acceptSuggestion` through like the existing confirm/correct events), the parent that wires card events to the composable (`TranscriptDrop.vue` / `ReviewMargin.vue`, follow the existing `correct` event), `frontend/src/lib/review.ts` (`JEV_REVIEW_LABEL`, exact text in Global Constraints)
- Test: `frontend/src/components/TranscriptionAnswer.test.ts`, `frontend/src/lib/review.test.ts` (label)

**Interfaces:**
- Consumes: Task 3's `lunaSuggestion`, `suggestionStatus`, `acceptSuggestion`.
- Produces: `TranscriptionAnswer` emits `accept-suggestion` (no payload) in addition to `confirm` and `correct`.

- [ ] **Step 1: Write failing tests** (exact copy):
  - `suggestionStatus 'loading'` → text `Luna is suggesting a correction…`; Yes and No enabled.
  - `ready` + `changed` → `Luna suggests: “<text>”` and the reason; buttons `Use suggestion`, `Yes, it's correct`, `No, type it`; clicking `Use suggestion` emits `accept-suggestion`; clicking `No, type it` opens the form with the input prefilled with the suggestion text.
  - `ready` + not changed → `Luna thinks this is correct as written`; buttons as today (`Yes` / `No`), form opens empty.
  - `failed` → `No suggestion available`; buttons as today.
  - pending correction disables all buttons (existing behaviour kept).
  - `JEV_REVIEW_LABEL` equals the exact string.
- [ ] **Step 2: Run** `cd frontend && npx vitest run src/components/TranscriptionAnswer.test.ts src/lib/review.test.ts` → FAIL.
- [ ] **Step 3: Implement**; keep existing test ids (`transcription-yes`, `transcription-no`, `correction-input`, …) and add `transcription-suggestion`, `transcription-use-suggestion`.
- [ ] **Step 4: Run** `npm test` → all pass (update existing label/flow tests only where the label text changed).
- [ ] **Step 5: Commit** `git add frontend/src && git commit -m "Show Luna's suggestion on transcription cards with Use suggestion and a prefilled correction"`

### Task 5: Show corrections in the transcript (display only)

**Files:**
- Modify: `frontend/src/components/TranscriptView.vue`
- Test: `frontend/src/components/TranscriptView.test.ts` (or the existing TranscriptView test file)

**Interfaces:**
- Consumes: `ReviewThread.correction` (already passed via the `comments` prop).

- [ ] **Step 1: Write failing tests**: a transcription comment with `correction: "sigmoid colon"` renders the original highlighted text inside `<del data-testid="transcript-original">` followed by `<ins data-testid="transcript-correction">sigmoid colon</ins>`; the first highlight run still carries `data-anchor-for="<id>"` and highlights keep `aria-describedby="comment-<id>"`; turn text content in the model is unchanged; a comment without `correction` renders exactly as before.
- [ ] **Step 2: Run** `cd frontend && npx vitest run src/components/TranscriptView*.test.ts` → FAIL.
- [ ] **Step 3: Implement**: after the last run of a corrected highlight, render the `<ins>`; wrap the highlight text in `<del>` (strikethrough, quiet colour). Don't change segment splitting (`lib/segments.ts`).
- [ ] **Step 4: Run** `npm test` and `npm run build` → pass.
- [ ] **Step 5: Commit** `git add frontend/src/components && git commit -m "Show transcription corrections inline (original struck through, display only)"`

### Task 6: Docs and end-to-end check

**Files:**
- Modify: `CLAUDE.md` (Transcript review bullet: transcription cards get Luna's suggestion via `POST /triage/suggest`; one line on what is sent to OpenAI), `docs/PRD-jev-triage.md` (short "Luna suggestion" section linking the spec)

- [ ] **Step 1:** Update the docs (concise; keep the "transcript is never edited" rule, now "stored text is never edited; corrections are shown inline").
- [ ] **Step 2: Verify** `cd backend && .venv/bin/pytest -q` and `cd frontend && npm test && npm run build` → all pass.
- [ ] **Step 3: Live check**: with the backend running, `curl -s -X POST localhost:8000/triage/suggest -H 'content-type: application/json' -d '{"turn_id":"t1","quote":"Your melanoma has a breast low thickness of two millimetres.","context":[]}'` → `changed: true`, suggestion contains `Breslow`.
- [ ] **Step 4: Commit** `git add CLAUDE.md docs/PRD-jev-triage.md && git commit -m "Document Luna transcription suggestions"`
