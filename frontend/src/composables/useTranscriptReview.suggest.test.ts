import { describe, expect, it, vi } from 'vitest'
import type { TranscriptionSuggester, TranscriptionSuggestion } from '@/lib/transcriptionSuggester'
import type { CheckResult, ClaimChecker, ReviewComment, ReviewEvent, ReviewSource, RoledTurn, SpanTriager } from '@/types'
import { useTranscriptReview } from './useTranscriptReview'

const tick = () => new Promise((r) => setTimeout(r, 0))

function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (error: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

/** A suggester the test drives: each call is recorded and settled by hand. It ignores abort, like a slow server. */
function manualSuggester() {
  const calls: {
    req: Parameters<TranscriptionSuggester>[0]
    signal: AbortSignal
    d: ReturnType<typeof deferred<TranscriptionSuggestion>>
  }[] = []
  const suggester: TranscriptionSuggester = (req, signal) => {
    const d = deferred<TranscriptionSuggestion>()
    calls.push({ req, signal, d })
    return d.promise
  }
  return { suggester, calls }
}

/** A checker that never answers, so claims stay `checking` and no fetch runs. */
const idleChecker: ClaimChecker = () => new Promise<CheckResult>(() => {})

const SUGGESTION: TranscriptionSuggestion = {
  text: 'The growth in your sigmoid colon is small.',
  changed: true,
  reason: 'colin → colon',
  model: 'gpt-6-luna',
}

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

/** t1 doctor A, t2 patient P, t3 doctor B, t4 doctor C (the triaged turn). */
const turns = () => [roled('t1', 'doctor', 'A'), roled('t2', 'patient', 'P'), roled('t3', 'doctor', 'B'), roled('t4', 'doctor', 'C')]

const triaged = (id: string, kind: 'claim' | 'transcription', base: 'claim' | 'skip' = 'claim'): ReviewComment => ({
  id,
  turn_id: 't4',
  quote: 'The growth in your sigmoid colin is small.',
  start: 0,
  end: 42,
  verdict: kind,
  issue: null,
  suggestion: null,
  source: null,
  triage: { kind, base_kind: base, p_claim: 0.9, p_asr: kind === 'transcription' ? 0.8 : null },
})

const listSource =
  (events: ReviewEvent[]): ReviewSource =>
  async function* () {
    for (const e of events) yield e
  }

const ev = (comment: ReviewComment): ReviewEvent => ({ type: 'comment', comment })

async function run(
  comments: ReviewComment[],
  options: { suggester: TranscriptionSuggester; triageSpan?: SpanTriager },
) {
  const r = useTranscriptReview({
    source: listSource([...comments.map(ev), { type: 'done' }]),
    sourceName: 'jev',
    checker: idleChecker,
    ...options,
  })
  await r.start(turns(), { sampleId: null })
  return r
}

const byId = (r: ReturnType<typeof useTranscriptReview>, id: string) => r.comments.value.find((c) => c.id === id)!

describe('useTranscriptReview Luna suggestions', () => {
  it('requests a suggestion for a transcription comment with up to 2 previous doctor turns, then stores it', async () => {
    const s = manualSuggester()
    const r = await run([triaged('x', 'transcription')], { suggester: s.suggester })
    expect(s.calls).toHaveLength(1)
    expect(s.calls[0]!.req).toEqual({ turn_id: 't4', quote: 'The growth in your sigmoid colin is small.', context: ['A', 'B'] })
    expect(byId(r, 'x')).toMatchObject({ suggestionStatus: 'loading', lunaSuggestion: null, correctionSource: null })

    s.calls[0]!.d.resolve(SUGGESTION)
    await tick()
    expect(byId(r, 'x').suggestionStatus).toBe('ready')
    expect(byId(r, 'x').lunaSuggestion).toEqual(SUGGESTION)
  })

  it('never asks for a suggestion on claim comments', async () => {
    const s = manualSuggester()
    const r = await run([triaged('c', 'claim')], { suggester: s.suggester })
    expect(s.calls).toHaveLength(0)
    expect(byId(r, 'c')).toMatchObject({ suggestionStatus: null, lunaSuggestion: null, correctionSource: null })
  })

  it('a failed suggestion leaves Yes working', async () => {
    const s = manualSuggester()
    const r = await run([triaged('x', 'transcription', 'skip')], { suggester: s.suggester })
    s.calls[0]!.d.reject(new Error('down'))
    await tick()
    expect(byId(r, 'x')).toMatchObject({ suggestionStatus: 'failed', lunaSuggestion: null })
    r.confirmTranscription('x')
    expect(byId(r, 'x')).toMatchObject({ confirmed: true, status: 'resolved' })
  })

  it('a failed suggestion leaves a typed correction working (source user)', async () => {
    const s = manualSuggester()
    const triager = vi.fn<SpanTriager>(async () => ({ kind: 'skip', p_claim: 0.1 }))
    const r = await run([triaged('x', 'transcription', 'skip')], { suggester: s.suggester, triageSpan: triager })
    s.calls[0]!.d.reject(new Error('down'))
    await tick()
    await r.correctTranscription('x', ' what was said ')
    expect(triager).toHaveBeenCalledTimes(1)
    expect(byId(r, 'x')).toMatchObject({ confirmed: false, correction: 'what was said', correctionSource: 'user' })
  })

  it('acceptSuggestion submits the suggestion text through the triager; the source is luna', async () => {
    const s = manualSuggester()
    const triager = vi.fn<SpanTriager>(async () => ({ kind: 'claim', p_claim: 0.9 }))
    const r = await run([triaged('x', 'transcription')], { suggester: s.suggester, triageSpan: triager })
    s.calls[0]!.d.resolve(SUGGESTION)
    await tick()
    await r.acceptSuggestion('x')
    expect(triager).toHaveBeenCalledTimes(1)
    expect(triager.mock.calls[0]![0]).toBe(SUGGESTION.text)
    expect(byId(r, 'x')).toMatchObject({
      confirmed: false,
      correction: SUGGESTION.text,
      correctionSource: 'luna',
      verdict: 'claim',
      checkedAs: SUGGESTION.text,
    })
  })

  it('acceptSuggestion does nothing while loading, after failure, or for an unchanged suggestion', async () => {
    const s = manualSuggester()
    const triager = vi.fn<SpanTriager>(async () => ({ kind: 'claim', p_claim: 0.9 }))
    const r = await run([triaged('a', 'transcription'), triaged('b', 'transcription'), triaged('c', 'transcription')], {
      suggester: s.suggester,
      triageSpan: triager,
    })
    await r.acceptSuggestion('a') // still loading
    s.calls[1]!.d.reject(new Error('down'))
    s.calls[2]!.d.resolve({ ...SUGGESTION, text: 'The growth in your sigmoid colin is small.', changed: false })
    await tick()
    await r.acceptSuggestion('b')
    await r.acceptSuggestion('c')
    expect(triager).not.toHaveBeenCalled()
    for (const id of ['a', 'b', 'c']) expect(byId(r, id)).toMatchObject({ confirmed: null, correctionSource: null })
  })

  it('typed text equal to the suggestion (after trimming) is luna; different text is user', async () => {
    const s = manualSuggester()
    const triager = vi.fn<SpanTriager>(async () => ({ kind: 'skip', p_claim: 0.1 }))
    const r = await run([triaged('x', 'transcription'), triaged('y', 'transcription')], {
      suggester: s.suggester,
      triageSpan: triager,
    })
    s.calls[0]!.d.resolve(SUGGESTION)
    s.calls[1]!.d.resolve(SUGGESTION)
    await tick()
    await r.correctTranscription('x', `  ${SUGGESTION.text} `)
    await r.correctTranscription('y', 'The growth in your sigmoid colon is tiny.')
    expect(byId(r, 'x').correctionSource).toBe('luna')
    expect(byId(r, 'y').correctionSource).toBe('user')
  })

  it('typing the quote back when Luna said it was unchanged is user', async () => {
    const s = manualSuggester()
    const triager = vi.fn<SpanTriager>(async () => ({ kind: 'skip', p_claim: 0.1 }))
    const r = await run([triaged('x', 'transcription')], { suggester: s.suggester, triageSpan: triager })
    const quote = 'The growth in your sigmoid colin is small.'
    s.calls[0]!.d.resolve({ ...SUGGESTION, text: quote, changed: false })
    await tick()
    await r.correctTranscription('x', quote)
    expect(byId(r, 'x').correctionSource).toBe('user')
  })

  it('does not set correctionSource while the correction is pending or when it fails', async () => {
    const s = manualSuggester()
    const answer = deferred<Awaited<ReturnType<SpanTriager>>>()
    const triager = vi.fn<SpanTriager>(() => answer.promise)
    const r = await run([triaged('x', 'transcription')], { suggester: s.suggester, triageSpan: triager })
    s.calls[0]!.d.resolve(SUGGESTION)
    await tick()
    const pending = r.acceptSuggestion('x')
    expect(byId(r, 'x')).toMatchObject({ correctionPending: true, correctionSource: null })
    answer.reject(new Error('down'))
    await pending
    expect(byId(r, 'x')).toMatchObject({ correctionPending: false, correctionSource: null, correction: null })
  })

  it('a suggestion arriving after Yes is stored but changes nothing else', async () => {
    const s = manualSuggester()
    const r = await run([triaged('x', 'transcription', 'skip')], { suggester: s.suggester })
    r.confirmTranscription('x')
    s.calls[0]!.d.resolve(SUGGESTION)
    await tick()
    expect(byId(r, 'x')).toMatchObject({
      lunaSuggestion: SUGGESTION,
      suggestionStatus: 'ready',
      confirmed: true,
      status: 'resolved',
      correction: null,
      correctionSource: null,
    })
  })

  it('reset() aborts a loading suggestion and a late answer writes nowhere', async () => {
    const s = manualSuggester()
    const r = await run([triaged('x', 'transcription')], { suggester: s.suggester })
    r.reset()
    expect(s.calls[0]!.signal.aborted).toBe(true)
    s.calls[0]!.d.resolve(SUGGESTION)
    await tick()
    expect(r.comments.value).toEqual([])
  })

  it('start() of a new review aborts a loading suggestion; the late answer does not reach the new comment', async () => {
    const s = manualSuggester()
    const r = useTranscriptReview({
      source: listSource([ev(triaged('x', 'transcription')), { type: 'done' }]),
      checker: idleChecker,
      suggester: s.suggester,
    })
    await r.start(turns(), { sampleId: null })
    await r.start(turns(), { sampleId: null }) // same comment id again
    expect(s.calls).toHaveLength(2)
    expect(s.calls[0]!.signal.aborted).toBe(true)
    expect(s.calls[1]!.signal.aborted).toBe(false)
    s.calls[0]!.d.resolve(SUGGESTION)
    await tick()
    expect(byId(r, 'x')).toMatchObject({ suggestionStatus: 'loading', lunaSuggestion: null })
  })

  it('an aborted suggestion that rejects with AbortError leaves no trace', async () => {
    const s = manualSuggester()
    const r = await run([triaged('x', 'transcription')], { suggester: s.suggester })
    r.reset()
    s.calls[0]!.d.reject(new DOMException('aborted', 'AbortError'))
    await tick()
    expect(r.comments.value).toEqual([])
  })

  it('a suggester that throws synchronously marks the suggestion failed', async () => {
    const r = await run([triaged('x', 'transcription')], {
      suggester: () => {
        throw new Error('boom')
      },
    })
    await tick()
    expect(byId(r, 'x').suggestionStatus).toBe('failed')
  })

  it('exports the Luna suggestion and correction source, nulls when there is none', async () => {
    const s = manualSuggester()
    const triager = vi.fn<SpanTriager>(async () => ({ kind: 'skip', p_claim: 0.1 }))
    const r = await run([triaged('x', 'transcription'), triaged('y', 'transcription'), triaged('c', 'claim')], {
      suggester: s.suggester,
      triageSpan: triager,
    })
    s.calls[0]!.d.resolve(SUGGESTION)
    s.calls[1]!.d.reject(new Error('down'))
    await tick()
    await r.acceptSuggestion('x')
    const rows = r.exportReview({ now: new Date('2026-11-28T00:00:00Z') }).data.comments
    const row = (id: string) => rows.find((c) => c.id === id)!
    expect(row('x')).toMatchObject({
      suggestion: null,
      luna_suggestion: SUGGESTION.text,
      luna_suggestion_changed: true,
      luna_suggestion_reason: 'colin → colon',
      luna_suggestion_model: 'gpt-6-luna',
      correction_source: 'luna',
    })
    for (const id of ['y', 'c'])
      expect(row(id)).toMatchObject({
        luna_suggestion: null,
        luna_suggestion_changed: null,
        luna_suggestion_reason: null,
        luna_suggestion_model: null,
        correction_source: null,
      })
  })
})
