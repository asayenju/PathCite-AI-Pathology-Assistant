import { mount } from '@vue/test-utils'
import { afterEach, describe, expect, it } from 'vitest'
import { h, nextTick } from 'vue'
import CommentActions from './CommentActions.vue'
import CommentCard from './CommentCard.vue'
import { EMPTY_TRIAGE_STATE, type ReviewThread } from '@/composables/useTranscriptReview'

function thread(over: Partial<ReviewThread> = {}): ReviewThread {
  return {
    id: 'c1',
    turn_id: 't0001',
    quote: 'stage two melanoma',
    start: 10,
    end: 28,
    verdict: 'inaccurate',
    issue: 'Stage IIA at most.',
    suggestion: null,
    source: null,
    status: 'open',
    disagreeReason: null,
    thread: [],
    ...EMPTY_TRIAGE_STATE,
    ...over,
  }
}

const mounted: ReturnType<typeof mount>[] = []
function mountActions(over: Partial<ReviewThread> = {}) {
  const w = mount(CommentActions, { props: { comment: thread(over) }, attachTo: document.body })
  mounted.push(w)
  return w
}

afterEach(() => {
  for (const w of mounted.splice(0)) w.unmount()
})

describe('CommentActions', () => {
  it('open: Resolve emits resolve, all buttons are type=button', async () => {
    const w = mountActions()
    expect(w.findAll('button').every((b) => b.attributes('type') === 'button')).toBe(true)
    await w.get('[data-testid="resolve"]').trigger('click')
    expect(w.emitted('resolve')).toHaveLength(1)
    expect(w.find('[data-testid="reopen"]').exists()).toBe(false)
  })

  it('Disagree opens the reason form, focuses it, and submits the raw text', async () => {
    const w = mountActions()
    await w.get('[data-testid="disagree"]').trigger('click')
    await nextTick()
    const reason = w.get('[data-testid="disagree-reason"]')
    expect(document.activeElement).toBe(reason.element)
    expect(w.text()).toContain('Why is the agent wrong? (optional)')
    expect(w.find('[data-testid="resolve"]').exists()).toBe(false)
    await reason.setValue('  Guideline says IIA  ')
    await w.get('[data-testid="disagree-form"]').trigger('submit')
    expect(w.emitted('disagree')).toEqual([['  Guideline says IIA  ']])
    expect(w.find('[data-testid="disagree-form"]').exists()).toBe(false)
  })

  it('submitting a blank reason emits null', async () => {
    const w = mountActions()
    await w.get('[data-testid="disagree"]').trigger('click')
    await w.get('[data-testid="disagree-reason"]').setValue('   ')
    await w.get('[data-testid="disagree-submit"]').trigger('click')
    expect(w.emitted('disagree')).toEqual([[null]])
  })

  it('Cancel closes the form without emitting and returns focus to Disagree', async () => {
    const w = mountActions()
    await w.get('[data-testid="disagree"]').trigger('click')
    await w.get('[data-testid="disagree-reason"]').setValue('draft')
    await w.get('[data-testid="disagree-cancel"]').trigger('click')
    await nextTick()
    expect(w.find('[data-testid="disagree-form"]').exists()).toBe(false)
    expect(w.emitted('disagree')).toBeUndefined()
    expect(document.activeElement).toBe(w.get('[data-testid="disagree"]').element)
    // The draft is discarded.
    await w.get('[data-testid="disagree"]').trigger('click')
    expect((w.get('[data-testid="disagree-reason"]').element as HTMLTextAreaElement).value).toBe('')
  })

  it('Escape cancels the form', async () => {
    const w = mountActions()
    await w.get('[data-testid="disagree"]').trigger('click')
    await w.get('[data-testid="disagree-reason"]').trigger('keydown', { key: 'Escape' })
    await nextTick()
    expect(w.find('[data-testid="disagree-form"]').exists()).toBe(false)
    expect(w.emitted('disagree')).toBeUndefined()
    expect(document.activeElement).toBe(w.get('[data-testid="disagree"]').element)
  })

  it.each(['resolved', 'disagreed'] as const)('%s: only Reopen, which emits reopen', async (status) => {
    const w = mountActions({ status })
    expect(w.find('[data-testid="resolve"]').exists()).toBe(false)
    expect(w.find('[data-testid="disagree"]').exists()).toBe(false)
    await w.get('[data-testid="reopen"]').trigger('click')
    expect(w.emitted('reopen')).toHaveLength(1)
  })

  describe('answered transcription cards', () => {
    const transcription = (base: 'claim' | 'skip' = 'skip'): Partial<ReviewThread> => ({
      verdict: 'transcription',
      issue: null,
      triage: { kind: 'transcription', base_kind: base, p_claim: 0.9, p_asr: 0.8 },
    })

    it('resolved via a correction: Undo instead of Reopen, named "Undo correction"', async () => {
      const w = mountActions({ ...transcription(), status: 'resolved', confirmed: false, correction: 'colon' })
      expect(w.find('[data-testid="reopen"]').exists()).toBe(false)
      const undo = w.get('[data-testid="undo-answer"]')
      expect(undo.text()).toBe('Undo')
      expect(undo.attributes('aria-label')).toBe('Undo correction')
      expect(undo.attributes('type')).toBe('button')
      await undo.trigger('click')
      expect(w.emitted('undo')).toHaveLength(1)
      expect(w.emitted('reopen')).toBeUndefined()
    })

    it('resolved via Yes: Undo named "Undo answer"', () => {
      const w = mountActions({ ...transcription(), status: 'resolved', confirmed: true })
      expect(w.find('[data-testid="reopen"]').exists()).toBe(false)
      expect(w.get('[data-testid="undo-answer"]').attributes('aria-label')).toBe('Undo answer')
    })

    it('became a claim: Resolve and Disagree stay, with Undo', async () => {
      const w = mountActions({
        ...transcription('claim'),
        verdict: 'claim',
        confirmed: false,
        correction: 'colon',
        checkedAs: 'colon',
        checkStatus: 'checking',
      })
      expect(w.find('[data-testid="resolve"]').exists()).toBe(true)
      expect(w.find('[data-testid="disagree"]').exists()).toBe(true)
      expect(w.find('[data-testid="reopen"]').exists()).toBe(false)
      await w.get('[data-testid="undo-answer"]').trigger('click')
      expect(w.emitted('undo')).toHaveLength(1)
    })

    it('became a claim and was resolved by hand: Undo replaces Reopen', () => {
      const w = mountActions({ ...transcription('claim'), verdict: 'claim', status: 'resolved', confirmed: true })
      expect(w.find('[data-testid="reopen"]').exists()).toBe(false)
      expect(w.get('[data-testid="undo-answer"]').attributes('aria-label')).toBe('Undo answer')
    })

    it('Reopen stays for fact-check comments, triaged claims and unanswered transcription cards', () => {
      for (const over of [
        { status: 'resolved' as const },
        {
          verdict: 'claim' as const,
          status: 'resolved' as const,
          triage: { kind: 'claim' as const, base_kind: 'claim' as const, p_claim: 0.9, p_asr: 0.05 },
        },
        { ...transcription(), status: 'resolved' as const },
      ]) {
        const w = mountActions(over)
        expect(w.find('[data-testid="reopen"]').exists()).toBe(true)
        expect(w.find('[data-testid="undo-answer"]').exists()).toBe(false)
      }
    })
  })

  it('clicks and Enter on the buttons do not activate the surrounding card', async () => {
    const comment = thread()
    const w = mount(CommentCard, {
      props: { comment, active: false },
      slots: { actions: () => h(CommentActions, { comment }) },
    })
    await w.get('[data-testid="resolve"]').trigger('click')
    await w.get('[data-testid="resolve"]').trigger('keydown', { key: 'Enter' })
    await w.get('[data-testid="disagree"]').trigger('click')
    await w.get('[data-testid="disagree-reason"]').trigger('keydown', { key: 'Enter' })
    expect(w.emitted('activate')).toBeUndefined()
    // The card itself still activates.
    await w.get('[data-testid="comment-card"]').trigger('click')
    expect(w.emitted('activate')).toEqual([['c1']])
  })
})

