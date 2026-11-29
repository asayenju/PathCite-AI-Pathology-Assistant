import { describe, expect, it, vi } from 'vitest'
import type { TranscriptionSuggestion, TranscriptionSuggester } from '@/lib/transcriptionSuggester'
import type {
  CheckedResult,
  CheckResult,
  ClaimChecker,
  ReviewComment,
  ReviewEvent,
  ReviewSource,
  RoledTurn,
  SpanTriager,
} from '@/types'
import { useTranscriptReview } from './useTranscriptReview'

const tick = () => new Promise((r) => setTimeout(r, 0))

const SUGGESTION: TranscriptionSuggestion = {
  text: 'The growth in your sigmoid colon is small.',
  changed: true,
  reason: 'colin → colon',
  model: 'gpt-6-luna',
}

const CHECKED: CheckedResult = {
  status: 'checked',
  verdict: 'accurate',
  issue: null,
  suggestion: null,
  needs_review: false,
  review_reasons: [],
  sources: [],
  model: 'gpt-6-luna',
  jev_model: 'jev-1',
  search_queries: [],
  confidence: null,
}

/** A checker the test settles by hand; it records each call's signal. */
function manualChecker() {
  const calls: { signal: AbortSignal; resolve: (r: CheckResult) => void }[] = []
  const checker: ClaimChecker = (_claim, signal) =>
    new Promise<CheckResult>((resolve) => {
      calls.push({ signal, resolve })
    })
  return { checker, calls }
}

const suggester: TranscriptionSuggester = async () => SUGGESTION

const roled = (id: string, role: RoledTurn['role'], text: string): RoledTurn => ({
  id,
  speaker: 'S1',
  start: null,
  end: null,
  text,
  is_final: true,
  words: [],
  min_confidence: null,
  role,
})

const triaged = (id: string, kind: 'claim' | 'transcription', base: 'claim' | 'skip' = 'claim'): ReviewComment => ({
  id,
  turn_id: 't1',
  quote: 'The growth in your sigmoid colin is small.',
  start: 0,
  end: 42,
  verdict: kind,
  issue: null,
  suggestion: null,
  source: null,
  triage: { kind, base_kind: base, p_claim: 0.9, p_asr: kind === 'transcription' ? 0.8 : null },
})

const factCheck: ReviewComment = {
  id: 'f',
  turn_id: 't1',
  quote: 'Aspirin cures it.',
  start: 0,
  end: 17,
  verdict: 'inaccurate',
  issue: 'No.',
  suggestion: null,
  source: null,
}

const listSource =
  (events: ReviewEvent[]): ReviewSource =>
  async function* () {
    for (const e of events) yield e
  }

async function run(comments: ReviewComment[], options: { triageSpan?: SpanTriager; checker?: ClaimChecker } = {}) {
  const r = useTranscriptReview({
    source: listSource([...comments.map((comment) => ({ type: 'comment', comment }) as ReviewEvent), { type: 'done' }]),
    sourceName: 'jev',
    checker: options.checker ?? manualChecker().checker,
    suggester,
    triageSpan: options.triageSpan,
  })
  await r.start([roled('t1', 'doctor', 'C')], { sampleId: null })
  await tick() // the suggestion lands
  return r
}

const byId = (r: ReturnType<typeof useTranscriptReview>, id: string) => r.comments.value.find((c) => c.id === id)!

/** The unanswered transcription state, Luna's suggestion kept. */
const UNANSWERED = {
  verdict: 'transcription',
  status: 'open',
  disagreeReason: null,
  confirmed: null,
  correction: null,
  checkedAs: null,
  correctionSource: null,
  correctionError: null,
  correctionPending: false,
  checkStatus: null,
  checkError: null,
  check: null,
  suggestionStatus: 'ready',
  lunaSuggestion: SUGGESTION,
}

describe('useTranscriptReview undoTranscriptionAnswer', () => {
  it('undoes Use suggestion that resolved the card as small talk', async () => {
    const triager = vi.fn<SpanTriager>(async () => ({ kind: 'skip', p_claim: 0.1 }))
    const r = await run([triaged('x', 'transcription', 'skip')], { triageSpan: triager })
    await r.acceptSuggestion('x')
    expect(byId(r, 'x')).toMatchObject({ status: 'resolved', confirmed: false, correctionSource: 'luna' })

    r.undoTranscriptionAnswer('x')
    expect(byId(r, 'x')).toMatchObject(UNANSWERED)
    expect(r.triageCounts.value.openTranscriptions).toBe(1)
  })

  it('undoes Use suggestion that became a claim: the check is aborted and its late answer writes nothing', async () => {
    const c = manualChecker()
    const triager = vi.fn<SpanTriager>(async () => ({ kind: 'claim', p_claim: 0.9 }))
    const r = await run([triaged('x', 'transcription')], { triageSpan: triager, checker: c.checker })
    await r.acceptSuggestion('x')
    expect(byId(r, 'x')).toMatchObject({ verdict: 'claim', checkStatus: 'checking', checkedAs: SUGGESTION.text })
    expect(c.calls).toHaveLength(1)

    r.undoTranscriptionAnswer('x')
    expect(c.calls[0]!.signal.aborted).toBe(true)
    expect(byId(r, 'x')).toMatchObject(UNANSWERED)

    c.calls[0]!.resolve(CHECKED)
    await tick()
    expect(byId(r, 'x')).toMatchObject(UNANSWERED)
  })

  it('undoes a checked claim that was manually resolved', async () => {
    const c = manualChecker()
    const triager = vi.fn<SpanTriager>(async () => ({ kind: 'claim', p_claim: 0.9 }))
    const r = await run([triaged('x', 'transcription')], { triageSpan: triager, checker: c.checker })
    await r.acceptSuggestion('x')
    c.calls[0]!.resolve(CHECKED)
    await tick()
    r.disagree('x', 'nope')
    r.undoTranscriptionAnswer('x')
    expect(byId(r, 'x')).toMatchObject(UNANSWERED)
  })

  it('undoes Yes, both on small talk and on a claim-based span', async () => {
    const r = await run([triaged('s', 'transcription', 'skip'), triaged('c', 'transcription', 'claim')])
    r.confirmTranscription('s')
    r.confirmTranscription('c')
    expect(byId(r, 's')).toMatchObject({ status: 'resolved', confirmed: true })
    expect(byId(r, 'c')).toMatchObject({ verdict: 'claim', confirmed: true })

    r.undoTranscriptionAnswer('s')
    r.undoTranscriptionAnswer('c')
    expect(byId(r, 's')).toMatchObject(UNANSWERED)
    expect(byId(r, 'c')).toMatchObject(UNANSWERED)
    // Answerable again.
    r.confirmTranscription('s')
    expect(byId(r, 's')).toMatchObject({ status: 'resolved', confirmed: true })
  })

  it('is a no-op on an unanswered transcription card, a triaged claim and a fact-check comment', async () => {
    const r = await run([triaged('x', 'transcription'), triaged('c', 'claim'), factCheck])
    r.resolve('f')
    const before = JSON.parse(JSON.stringify(r.comments.value))
    r.undoTranscriptionAnswer('x')
    r.undoTranscriptionAnswer('c')
    r.undoTranscriptionAnswer('f')
    r.undoTranscriptionAnswer('missing')
    expect(JSON.parse(JSON.stringify(r.comments.value))).toEqual(before)
  })

  it('the export after Undo shows the unanswered state', async () => {
    const triager = vi.fn<SpanTriager>(async () => ({ kind: 'skip', p_claim: 0.1 }))
    const r = await run([triaged('x', 'transcription', 'skip')], { triageSpan: triager })
    await r.acceptSuggestion('x')
    r.undoTranscriptionAnswer('x')
    const row = r.exportReview({ now: new Date('2026-11-29T00:00:00Z') }).data.comments[0]!
    expect(row).toMatchObject({
      verdict: 'transcription',
      status: 'open',
      disagree_reason: null,
      confirmed: null,
      correction: null,
      checked_as: null,
      check_status: null,
      check: null,
      correction_source: null,
      luna_suggestion: SUGGESTION.text,
      luna_suggestion_changed: true,
    })
  })
})
