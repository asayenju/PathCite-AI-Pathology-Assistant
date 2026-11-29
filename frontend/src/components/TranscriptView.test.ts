import { mount } from '@vue/test-utils'
import { afterEach, describe, expect, it, vi } from 'vitest'
import TranscriptView from './TranscriptView.vue'
import { EMPTY_TRIAGE_STATE, type CommentStatus, type ReviewThread } from '@/composables/useTranscriptReview'
import { anchorComment } from '@/lib/review'
import { formatClock } from '@/lib/transcripts'
import { HIGHLIGHT_FADE_MS, MARKER_TRANSITION_MS } from '@/lib/reviewMotion'
import { stubReducedMotion, unstubMatchMedia } from '@/test-utils/matchMedia'
import { breastIdc } from '@/mocks/review/breastIdc'
import { crcAdenocarcinoma } from '@/mocks/review/crcAdenocarcinoma'
import type { MockComment } from '@/mocks/review/types'
import breastImport from '@/mocks/review/__fixtures__/breast_idc.import.json'
import crcImport from '@/mocks/review/__fixtures__/crc_adenocarcinoma.import.json'
import type { Role, TranscriptImport, TranscriptTurn } from '@/types'

const turns: TranscriptTurn[] = [
  {
    id: 't0001',
    speaker: 'S1',
    start: 65.4,
    end: 70,
    text: 'The biopsy shows adenocarcinoma.',
    is_final: true,
    words: [
      { text: 'The', start: 65.4, end: 65.6, confidence: 0.99 },
      { text: 'biopsy', start: 65.6, end: 66, confidence: 0.95 },
      { text: 'shows', start: 66, end: 66.3, confidence: null },
      { text: 'adenocarcinoma.', start: 66.3, end: 67, confidence: 0.41 },
    ],
    min_confidence: 0.41,
  },
  { id: 't0002', speaker: 'S2', start: null, end: null, text: 'What does that mean?', is_final: true, words: [], min_confidence: null },
  { id: 't0003', speaker: 'S3', start: 3, end: 4, text: 'Hm.', is_final: true, words: [], min_confidence: null },
]

const mountView = () => mount(TranscriptView, { props: { turns, roles: { S1: 'doctor', S2: 'patient', S3: null } } })

afterEach(() => vi.unstubAllGlobals())

describe('TranscriptView', () => {
  it('writes the role out on each turn', () => {
    const w = mountView()
    expect(w.get('[data-testid="turn-t0001"] [data-testid="turn-role"]').text()).toBe('Doctor')
    expect(w.get('[data-testid="turn-t0002"] [data-testid="turn-role"]').text()).toBe('Patient')
    expect(w.get('[data-testid="turn-t0003"] [data-testid="turn-role"]').text()).toBe('Unassigned')
    expect(w.get('[data-testid="turn-t0001"]').text()).toContain('S1')
  })

  it('formats timestamps as m:ss, or a dash when unknown', () => {
    const w = mountView()
    expect(w.get('[data-testid="turn-t0001"] [data-testid="turn-time"]').text()).toBe('1:05')
    expect(w.get('[data-testid="turn-t0002"] [data-testid="turn-time"]').text()).toBe('—')
    expect(formatClock(0)).toBe('0:00')
    expect(formatClock(125)).toBe('2:05')
  })

  it('underlines only low-confidence words, with the percentage in the tooltip', async () => {
    const w = mountView()
    const low = w.findAll('[data-testid="low-confidence-word"]')
    expect(low).toHaveLength(1)
    expect(low[0]!.classes()).toContain('decoration-dotted')
    expect(low[0]!.text()).toContain('adenocarcinoma.')
    expect(low[0]!.text()).toContain('transcription confidence 41%')
    expect(w.get('[data-testid="turn-t0001"]').text()).toContain('The biopsy shows')
  })

  it('opens the tooltip on focus with "Transcription confidence 41%"', async () => {
    // jsdom has no ResizeObserver; the tooltip's floating positioning needs one.
    vi.stubGlobal(
      'ResizeObserver',
      class {
        observe() {}
        unobserve() {}
        disconnect() {}
      },
    )
    const w = mount(TranscriptView, {
      props: { turns, roles: {} },
      attachTo: document.body,
    })
    await w.get('[data-testid="low-confidence-word"]').trigger('focus')
    await new Promise((r) => setTimeout(r, 0))
    expect(document.body.textContent).toContain('Transcription confidence 41%')
    w.unmount()
  })

  it('renders plain text for turns without words', () => {
    const w = mountView()
    expect(w.get('[data-testid="turn-t0002"]').text()).toContain('What does that mean?')
    expect(w.get('[data-testid="turn-t0002"]').find('[data-testid="low-confidence-word"]').exists()).toBe(false)
  })
})

/** Mock comments anchored against their fixture turns, as the review composable would hold them. */
function threads(imp: TranscriptImport, mocks: MockComment[], status: Record<string, CommentStatus> = {}): ReviewThread[] {
  return mocks.map(({ clarification: _c, ...m }) => {
    const turn = imp.turns.find((t) => t.id === m.turn_id)!
    const a = anchorComment(turn, m.quote)
    return {
      ...m,
      start: a?.start ?? null,
      end: a?.end ?? null,
      status: status[m.id] ?? 'open',
      disagreeReason: null,
      thread: [],
      ...EMPTY_TRIAGE_STATE,
    }
  })
}
const rolesOf = (imp: TranscriptImport) =>
  Object.fromEntries(imp.speakers.map((s) => [s.id, s.suggested_role])) as Record<string, Role | null>

const crc = crcImport as TranscriptImport
const breast = breastImport as TranscriptImport
const crcComments = threads(crc, crcAdenocarcinoma)

const mountReview = (props: Partial<InstanceType<typeof TranscriptView>['$props']> = {}, imp = crc, comments = crcComments) =>
  mount(TranscriptView, { props: { turns: imp.turns, roles: rolesOf(imp), comments, ...props } })

describe('TranscriptView highlights', () => {
  it('anchors each placed comment once, with data-comment-ids on every mark', () => {
    const w = mountReview()
    for (const c of crcComments) {
      const anchors = w.findAll(`[data-anchor-for="${c.id}"]`)
      expect(anchors).toHaveLength(c.start === null ? 0 : 1)
    }
    expect(w.find('[data-anchor-for="crc-8"]').exists()).toBe(false) // orphan
    const marks = w.findAll('mark')
    expect(marks.length).toBeGreaterThan(0)
    for (const m of marks) expect(m.attributes('data-comment-ids')).toMatch(/^[\w-]+( [\w-]+)*$/)
    const crc2 = w.get('[data-anchor-for="crc-2"]')
    expect(crc2.element.tagName).toBe('MARK')
    expect(crc2.text()).toContain("Because it's moderately differentiated")
    expect(crc2.attributes('aria-describedby')).toBe('comment-crc-2')
    expect(crc2.attributes('tabindex')).toBe('0')
    expect(crc2.classes()).toContain('bg-eosin/15')
    expect(crc2.text()).toContain('(inaccurate statement)')
  })

  it('stacks the crc-5 / crc-6 overlap with a darker tint and shortest-first ids', () => {
    const w = mountReview()
    const marks = w.get('[data-testid="turn-t0011"]').findAll('mark')
    expect(marks.map((m) => m.attributes('data-comment-ids'))).toEqual(['crc-5', 'crc-6 crc-5', 'crc-5'])
    expect(marks[0]!.attributes('data-anchor-for')).toBe('crc-5')
    expect(marks[1]!.attributes('data-anchor-for')).toBe('crc-6')
    expect(marks[1]!.text()).toBe('how deep the tumor goes (incomplete statement)')
    expect(marks[1]!.classes()).toContain('bg-amber/30')
    expect(marks[1]!.attributes('aria-describedby')).toBe('comment-crc-6')
    expect(marks[2]!.text()).toContain('(accurate statement)')
  })

  it('leaves accurate-only marks unfocusable and inert', async () => {
    const w = mountReview()
    const accurate = w.get('[data-anchor-for="crc-1"]')
    expect(accurate.attributes('tabindex')).toBeUndefined()
    expect(accurate.attributes('aria-describedby')).toBeUndefined()
    expect(accurate.classes()).not.toContain('cursor-pointer')
    expect(accurate.findAll('[data-testid="verdict-icon"]')).toHaveLength(1)
    await accurate.trigger('click')
    await accurate.trigger('keydown', { key: 'Enter' })
    expect(w.emitted('activate')).toBeUndefined()
  })

  it('emits activate with the shortest covering issue on click, Enter and Space', async () => {
    const w = mountReview()
    const overlap = w.get('[data-testid="turn-t0011"]').findAll('mark')[1]!
    await overlap.trigger('click')
    await overlap.trigger('keydown', { key: 'Enter' })
    await overlap.trigger('keydown', { key: ' ' })
    await overlap.trigger('keydown', { key: 'a' })
    expect(w.emitted('activate')).toEqual([['crc-6'], ['crc-6'], ['crc-6']])
  })

  it('tints the active comment (no ring, no box corners) and fades resolved ones', () => {
    const comments = threads(crc, crcAdenocarcinoma, { 'crc-3': 'resolved' })
    const w = mountReview({ activeCommentId: 'crc-2' }, crc, comments)
    const active = w.get('[data-anchor-for="crc-2"]')
    expect(active.classes().some((c) => c.startsWith('ring-'))).toBe(false)
    expect(active.classes()).toEqual(expect.arrayContaining(['border-solid', 'rounded-none']))
    expect(active.classes()).not.toContain('rounded-[2px]')
    const resolved = w.get('[data-anchor-for="crc-3"]')
    expect(resolved.classes().some((c) => c.startsWith('ring-'))).toBe(false)
    expect(resolved.classes()).not.toContain('border-solid')
    expect(resolved.classes()).toContain('bg-eosin/5')
    expect(resolved.attributes('tabindex')).toBe('0')
  })

  it('highlights text-only turns (breast fixture has no words)', () => {
    const comments = threads(breast, breastIdc)
    const w = mountReview({}, breast, comments)
    const brc2 = w.get('[data-anchor-for="brc-2"]')
    expect(brc2.text()).toContain("It's estrogen receptor and progesterone receptor positive, and HER2 negative.")
    expect(w.find('[data-testid="low-confidence-word"]').exists()).toBe(false)
    expect(w.get('[data-testid="turn-t0007"]').text()).toContain(breast.turns.find((t) => t.id === 't0007')!.text)
  })

  it('keeps the low-confidence underline inside a highlight', () => {
    // crc-1 is on t0005; put an issue over the low-confidence "sigmoid" and the planted "colin" there.
    const turn = crc.turns.find((t) => t.id === 't0005')!
    const a = anchorComment(turn, 'your sigmoid colin')!
    const comment: ReviewThread = {
      ...crcComments[1]!,
      id: 'x-1',
      turn_id: 't0005',
      quote: 'your sigmoid colin',
      start: a.start,
      end: a.end,
    }
    const w = mountReview({}, crc, [comment])
    const mark = w.get('[data-anchor-for="x-1"]')
    expect(mark.element.textContent).toBe('your ')
    // Spacing survives the split: the paragraph reads as the turn text plus screen-reader notes.
    const para = w.get('[data-testid="turn-t0005"] p.leading-relaxed').element.textContent
    expect(para).toBe(
      turn.text
        .replace('sigmoid', 'sigmoid (transcription confidence 52%)')
        .replace('colin ', 'colin (transcription confidence 41%) (inaccurate statement) '),
    )
    const low = w.get('[data-testid="turn-t0005"] [data-testid="low-confidence-word"]')
    expect(low.text()).toContain('sigmoid')
    expect(low.text()).toContain('transcription confidence 52%')
    expect(low.element.closest('mark')?.getAttribute('data-comment-ids')).toBe('x-1')
    expect(low.classes()).toContain('decoration-dotted')
    // Thinner and closer to the text, so it doesn't run into the highlight's bottom border.
    expect(low.classes()).toEqual(expect.arrayContaining(['underline-offset-2', 'decoration-1']))
    expect(low.classes()).not.toContain('underline-offset-4')
  })

  it('keeps the wider underline for low-confidence words outside a highlight', () => {
    const low = mountView().get('[data-testid="low-confidence-word"]')
    expect(low.classes()).toEqual(expect.arrayContaining(['underline-offset-4', 'decoration-2']))
  })
})

describe('TranscriptView Jev triage highlights', () => {
  const simple: TranscriptTurn[] = [
    { id: 't1', speaker: 'S1', start: null, end: null, text: 'Staging tells us a lot. Your sigmoid colin is fine.', is_final: true, words: [], min_confidence: null },
  ]
  const triaged = (id: string, verdict: 'claim' | 'transcription', start: number, end: number, over: Partial<ReviewThread> = {}): ReviewThread => ({
    id,
    turn_id: 't1',
    quote: simple[0]!.text.slice(start, end),
    start,
    end,
    verdict,
    issue: null,
    suggestion: null,
    source: null,
    triage: { kind: verdict, base_kind: 'claim', p_claim: 0.9, p_asr: verdict === 'transcription' ? 0.9 : 0.1 },
    status: 'open',
    disagreeReason: null,
    thread: [],
    ...EMPTY_TRIAGE_STATE,
    ...over,
  })
  const mountTriage = (comments: ReviewThread[]) =>
    mount(TranscriptView, { props: { turns: simple, roles: { S1: 'doctor' }, comments } })

  it('marks a claim in hematoxylin blue with an icon, a label and the DOM contract', () => {
    const w = mountTriage([triaged('t1:0', 'claim', 0, 23)])
    const mark = w.get('[data-anchor-for="t1:0"]')
    expect(mark.element.tagName).toBe('MARK')
    expect(mark.attributes('aria-describedby')).toBe('comment-t1:0')
    expect(mark.attributes('tabindex')).toBe('0')
    expect(mark.classes()).toEqual(expect.arrayContaining(['border-hema', 'bg-hema/15']))
    expect(mark.find('[data-testid="verdict-icon"]').classes()).toContain('text-hema')
    expect(mark.text()).toBe('Staging tells us a lot. (claim)')
  })

  it('marks a possible transcription error with a dashed underline, a ? icon and a label', () => {
    const w = mountTriage([triaged('t1:24', 'transcription', 24, 51)])
    const mark = w.get('[data-anchor-for="t1:24"]')
    expect(mark.attributes('aria-describedby')).toBe('comment-t1:24')
    expect(mark.classes()).toEqual(expect.arrayContaining(['border-b-2', 'border-dashed']))
    // An explicit transparent background: without one the browser's default yellow mark shows.
    expect(mark.classes().filter((c) => c.startsWith('bg-'))).toEqual(['bg-transparent'])
    expect(mark.find('[data-testid="verdict-icon"]').classes()).toContain('lucide-circle-question-mark')
    expect(mark.text()).toBe('Your sigmoid colin is fine. (possible transcription error)')
  })

  it('shows the selected transcription span as a soft tint with a solid underline, not a ring', () => {
    const w = mount(TranscriptView, {
      props: { turns: simple, roles: { S1: 'doctor' }, comments: [triaged('t1:24', 'transcription', 24, 51)], activeCommentId: 't1:24' },
    })
    const mark = w.get('[data-anchor-for="t1:24"]')
    expect(mark.attributes('aria-describedby')).toBe('comment-t1:24')
    expect(mark.classes()).toEqual(expect.arrayContaining(['bg-ink/10', 'border-solid', 'border-b-2', 'rounded-none']))
    expect(mark.classes()).not.toContain('border-dashed')
    expect(mark.classes().some((c) => c.startsWith('ring-'))).toBe(false)
  })

  it('shows the selected claim with a stronger hematoxylin tint', () => {
    const w = mount(TranscriptView, {
      props: { turns: simple, roles: { S1: 'doctor' }, comments: [triaged('t1:0', 'claim', 0, 23)], activeCommentId: 't1:0' },
    })
    const mark = w.get('[data-anchor-for="t1:0"]')
    expect(mark.classes()).toEqual(expect.arrayContaining(['bg-hema/30', 'border-solid']))
    expect(mark.classes()).not.toContain('bg-hema/15')
  })

  it('gives every highlight an explicit background (no default mark yellow)', () => {
    const w = mountTriage([
      triaged('t1:0', 'claim', 0, 23),
      triaged('t1:24', 'transcription', 24, 51, { status: 'resolved', confirmed: true }),
    ])
    for (const mark of w.findAll('mark')) expect(mark.classes().some((c) => c.startsWith('bg-'))).toBe(true)
  })

  it('fades a resolved triage highlight but keeps it focusable', () => {
    const w = mountTriage([triaged('t1:24', 'transcription', 24, 51, { status: 'resolved', confirmed: true })])
    const mark = w.get('[data-anchor-for="t1:24"]')
    expect(mark.classes()).toContain('border-ink/30')
    expect(mark.attributes('tabindex')).toBe('0')
  })

  it('never changes the transcript text', () => {
    const w = mountTriage([triaged('t1:24', 'claim', 24, 51, { checkedAs: 'Your sigmoid colon is fine.', correction: 'x' })])
    expect(w.get('[data-testid="turn-t1"]').text()).toContain('Your sigmoid colin is fine.')
    expect(w.get('[data-testid="turn-t1"]').text()).not.toContain('colon')
  })
})

describe('TranscriptView transcription corrections (display only)', () => {
  const text = 'Staging tells us a lot. Your sigmoid colin is fine.'
  const simple: TranscriptTurn[] = [
    { id: 't1', speaker: 'S1', start: null, end: null, text, is_final: true, words: [], min_confidence: null },
  ]
  // "sigmoid colin" is 29..42.
  const thread = (id: string, kind: 'claim' | 'transcription', start: number, end: number, over: Partial<ReviewThread> = {}): ReviewThread => ({
    id,
    turn_id: 't1',
    quote: text.slice(start, end),
    start,
    end,
    verdict: kind,
    issue: null,
    suggestion: null,
    source: null,
    triage: { kind, base_kind: 'claim', p_claim: 0.9, p_asr: kind === 'transcription' ? 0.9 : 0.1 },
    status: 'open',
    disagreeReason: null,
    thread: [],
    ...EMPTY_TRIAGE_STATE,
    ...over,
  })
  const corrected = (over: Partial<ReviewThread> = {}) =>
    thread('t1:29', 'transcription', 29, 42, { status: 'resolved', confirmed: false, correction: 'sigmoid colon', ...over })
  const mountWith = (comments: ReviewThread[]) =>
    mount(TranscriptView, { props: { turns: simple, roles: { S1: 'doctor' }, comments } })
  const follows = (a: Element, b: Element) => (a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING) !== 0

  it('strikes the original through and shows the correction after it', () => {
    const w = mountWith([corrected()])
    const dels = w.findAll('del[data-testid="transcript-original"]')
    expect(dels).toHaveLength(1)
    expect(dels[0]!.text()).toContain('sigmoid colin')
    const ins = w.findAll('ins[data-testid="transcript-correction"]')
    expect(ins).toHaveLength(1)
    expect(ins[0]!.text()).toBe('sigmoid colon')
    expect(follows(dels[0]!.element, ins[0]!.element)).toBe(true)
    // The text after the span follows the correction.
    expect(w.get('[data-testid="turn-t1"] p.leading-relaxed').text()).toMatch(/sigmoid colin.*sigmoid colon.*is fine\./)
  })

  it('keeps the review DOM contract on the corrected highlight', () => {
    const w = mountWith([corrected()])
    const mark = w.get('[data-anchor-for="t1:29"]')
    expect(mark.element.tagName).toBe('MARK')
    expect(mark.attributes('aria-describedby')).toBe('comment-t1:29')
    expect(mark.find('del[data-testid="transcript-original"]').exists()).toBe(true)
  })

  it('still renders the correction once the card switched to a claim (triage.kind stays transcription)', () => {
    const w = mountWith([corrected({ verdict: 'claim', checkedAs: 'Your sigmoid colon is fine.' })])
    expect(w.findAll('del[data-testid="transcript-original"]')).toHaveLength(1)
    expect(w.get('ins[data-testid="transcript-correction"]').text()).toBe('sigmoid colon')
  })

  it('strikes every run of a split highlight and puts one correction after the last', () => {
    // A claim over 0..36 splits the transcription span into 29..36 and 36..42.
    const w = mountWith([thread('t1:0', 'claim', 0, 36), corrected()])
    const dels = w.findAll('del[data-testid="transcript-original"]')
    expect(dels.map((d) => d.element.textContent!.replace(/\s*\(.*\)$/, ''))).toEqual(['sigmoid', ' colin'])
    const ins = w.findAll('ins[data-testid="transcript-correction"]')
    expect(ins).toHaveLength(1)
    expect(follows(dels[1]!.element, ins[0]!.element)).toBe(true)
    expect(w.get('[data-anchor-for="t1:29"]').attributes('aria-describedby')).toBe('comment-t1:29')
  })

  it('never changes the turn text in the model', () => {
    const turnsCopy = structuredClone(simple)
    mountWith([corrected()])
    expect(simple).toEqual(turnsCopy)
    expect(simple[0]!.text).toBe(text)
  })

  it('renders exactly as before without a correction, or for a non-transcription comment', () => {
    const plain = mountWith([thread('t1:29', 'transcription', 29, 42)])
    const claimWithCorrection = mountWith([thread('t1:29', 'claim', 29, 42, { correction: 'x' })])
    for (const w of [plain, claimWithCorrection]) {
      expect(w.find('del').exists()).toBe(false)
      expect(w.find('ins').exists()).toBe(false)
    }
    expect(plain.get('[data-anchor-for="t1:29"]').html()).toBe(
      mountWith([thread('t1:29', 'transcription', 29, 42, { correction: null, confirmed: true })])
        .get('[data-anchor-for="t1:29"]')
        .html(),
    )
  })
})

describe('TranscriptView review progress', () => {
  it('dims doctor turns not reviewed yet and marks the current one', () => {
    const w = mountReview({ reviewing: true, currentTurnId: 't0007', doneTurnIds: ['t0001', 't0003', 't0005'] })
    expect(w.get('[data-testid="turn-t0005"]').classes()).not.toContain('opacity-50')
    expect(w.get('[data-testid="turn-t0007"]').classes()).not.toContain('opacity-50')
    expect(w.get('[data-testid="turn-t0009"]').classes()).toContain('opacity-50')
    expect(w.get('[data-testid="turn-t0008"]').classes()).not.toContain('opacity-50') // patient
    const pills = w.findAll('[data-testid="reviewing-pill"]')
    expect(pills).toHaveLength(1)
    expect(w.get('[data-testid="turn-t0007"] [data-testid="reviewing-pill"]').text()).toBe('Reviewing…')
    expect(pills[0]!.classes()).not.toContain('motion-safe:animate-pulse') // a pulsing pill read as flicker
    expect(pills[0]!.find('svg').classes()).toContain('motion-safe:animate-spin')
    const live = w.get('[data-testid="review-live"]')
    expect(live.attributes('aria-live')).toBe('polite')
    expect(live.text()).toBe('Reviewing turn at 0:32')
  })

  it('does not dim or show a pill before a review starts', () => {
    const w = mountReview({ currentTurnId: 't0007' })
    expect(w.find('[data-testid="reviewing-pill"]').exists()).toBe(false)
    expect(w.findAll('li.opacity-50')).toHaveLength(0)
    expect(w.get('[data-testid="review-live"]').text()).toBe('')
  })

  it('drops the inner scroll box when scroll is false', () => {
    expect(mountReview().get('[data-testid="transcript-turns"]').classes()).toContain('max-h-[32rem]')
    const list = mountReview({ scroll: false }).get('[data-testid="transcript-turns"]')
    expect(list.classes()).not.toContain('max-h-[32rem]')
    expect(list.classes()).not.toContain('overflow-y-auto')
    expect(list.attributes('tabindex')).toBeUndefined()
  })
})

describe('TranscriptView reveal animation (issue #39)', () => {
  afterEach(() => {
    vi.useRealTimers()
    unstubMatchMedia()
  })

  const fadingIds = (w: ReturnType<typeof mount>) =>
    w.findAll('mark.review-mark-in').flatMap((m) => m.attributes('data-comment-ids')!.split(' '))

  it('carries the shared timings as CSS custom properties', () => {
    const style = mountReview().get('[data-testid="transcript-view"]').attributes('style')
    expect(style).toContain(`--review-mark-ms: ${HIGHLIGHT_FADE_MS}ms`)
    expect(style).toContain(`--review-marker-ms: ${MARKER_TRANSITION_MS}ms`)
  })

  it('fades a highlight in only when it first appears, not on re-render or status changes', async () => {
    vi.useFakeTimers()
    const first = crcComments.filter((c) => c.id === 'crc-2')
    const w = mountReview({}, crc, first)
    expect(fadingIds(w)).toContain('crc-2')
    await vi.advanceTimersByTimeAsync(HIGHLIGHT_FADE_MS + 100)
    expect(w.findAll('mark.review-mark-in')).toHaveLength(0)

    // A status change (Show resolved, Resolve) re-renders the marks without animating them again.
    await w.setProps({ comments: first.map((c) => ({ ...c, status: 'resolved' as CommentStatus })) })
    expect(w.findAll('mark.review-mark-in')).toHaveLength(0)

    // A newly arrived comment fades in, and only it.
    const added = crcComments.find((c) => c.id !== 'crc-2' && c.start !== null && c.turn_id !== first[0]!.turn_id)!
    await w.setProps({ comments: [...first, added] })
    expect(fadingIds(w)).toContain(added.id)
    expect(fadingIds(w)).not.toContain('crc-2')
  })

  it('does not fade highlights in with prefers-reduced-motion', () => {
    stubReducedMotion(true)
    expect(mountReview().findAll('mark.review-mark-in')).toHaveLength(0)
  })

  it('gives each doctor turn a review state that transitions between waiting, reviewing and done', () => {
    const w = mountReview({ reviewing: true, currentTurnId: 't0007', doneTurnIds: ['t0001', 't0003', 't0005'] })
    const state = (id: string) => w.get(`[data-testid="turn-${id}"]`).attributes('data-review-state')
    expect(state('t0005')).toBe('done')
    expect(state('t0007')).toBe('reviewing')
    expect(state('t0009')).toBe('waiting')
    expect(state('t0008')).toBeUndefined() // patient
    for (const li of w.findAll('[data-turn-id]')) expect(li.classes()).toContain('review-turn')
  })
})
