<script setup lang="ts">
import { computed, nextTick, ref, useId } from 'vue'
import { Check, LoaderCircle, PencilLine, Sparkles } from 'lucide-vue-next'
import { Button } from '@/components/ui/button'
import type { ReviewThread } from '@/composables/useTranscriptReview'

/**
 * The Yes / No answer on a Jev transcription card ("Possible transcription error. Is this correct?"). Presentational:
 * it emits `confirm` (Yes) or `correct` with the typed text (No → "What was said?" → Submit), and the host calls
 * useTranscriptReview's confirmTranscription / correctTranscription. The transcript text is never edited.
 *
 * Luna's suggestion (`suggestionStatus` / `lunaSuggestion`) is shown above the buttons. When Luna changed the sentence,
 * the card offers "Use suggestion" (emits `accept-suggestion`, the host calls acceptSuggestion), "Yes, it's correct" and
 * "No, type it", and the form opens prefilled with the suggestion. Otherwise (loading, unchanged, failed) the buttons and
 * the empty form are as before, so a missing suggestion never blocks the card. Luna never applies anything by itself.
 *
 * Submit is disabled for blank text and while the correction is being checked (`correctionPending`); a failed check
 * shows `correctionError` and keeps the form and its text, so the card stays answerable. After No, focus moves to the
 * input; Escape or Cancel closes the form and returns focus to No. Clicks stop here so they don't activate the card.
 */
const props = defineProps<{ comment: ReviewThread }>()

const emit = defineEmits<{ confirm: []; correct: [text: string]; 'accept-suggestion': [] }>()

const correcting = ref(false)
const text = ref('')
const inputEl = ref<HTMLInputElement | null>(null)
const noButton = ref<{ $el: HTMLElement } | null>(null)
const inputId = `correction-${useId()}`
const errorId = `${inputId}-error`

const pending = computed(() => props.comment.correctionPending)
const canSubmit = computed(() => !pending.value && text.value.trim().length > 0)
/** Luna's changed sentence, only once the request is ready; null while loading, unchanged or failed. */
const offered = computed(() => {
  const luna = props.comment.lunaSuggestion
  return props.comment.suggestionStatus === 'ready' && luna?.changed ? luna : null
})

async function openForm() {
  // Prefill only when opening, so a suggestion arriving later never overwrites what the reviewer typed.
  if (!correcting.value) text.value = offered.value?.text ?? ''
  correcting.value = true
  await nextTick()
  inputEl.value?.focus()
}

async function cancel() {
  correcting.value = false
  text.value = ''
  await nextTick()
  noButton.value?.$el.focus()
}

function submit() {
  if (!canSubmit.value) return
  emit('correct', text.value)
}
</script>

<template>
  <div class="space-y-2" data-testid="transcription-answer" @click.stop>
    <div
      v-if="comment.suggestionStatus"
      aria-live="polite"
      class="rounded-glass bg-bench px-2 py-1.5 text-sm"
      data-testid="transcription-suggestion"
    >
      <p v-if="comment.suggestionStatus === 'loading'" class="flex items-center gap-1.5 text-quiet">
        <LoaderCircle class="size-3.5 motion-safe:animate-spin" aria-hidden="true" />
        Luna is suggesting a correction…
      </p>
      <template v-else-if="offered">
        <p class="flex items-start gap-1.5 font-medium">
          <Sparkles class="mt-0.5 size-3.5 shrink-0 text-quiet" aria-hidden="true" />
          <span>Luna suggests: “{{ offered.text }}”</span>
        </p>
        <p v-if="offered.reason" class="mt-0.5 text-quiet">{{ offered.reason }}</p>
      </template>
      <p v-else-if="comment.suggestionStatus === 'ready'" class="text-quiet">Luna thinks this is correct as written</p>
      <p v-else class="text-quiet">No suggestion available</p>
    </div>

    <div role="group" aria-label="Is this correct?" class="flex flex-wrap gap-2">
      <Button
        v-if="offered"
        type="button"
        size="sm"
        :disabled="pending"
        data-testid="transcription-use-suggestion"
        @click="emit('accept-suggestion')"
      >
        <Sparkles aria-hidden="true" />
        Use suggestion
      </Button>
      <Button
        type="button"
        size="sm"
        :variant="offered ? 'outline' : 'default'"
        :disabled="pending"
        data-testid="transcription-yes"
        @click="emit('confirm')"
      >
        <Check aria-hidden="true" />
        {{ offered ? "Yes, it's correct" : 'Yes' }}
      </Button>
      <Button
        ref="noButton"
        type="button"
        size="sm"
        variant="outline"
        :disabled="pending"
        :aria-expanded="correcting ? 'true' : 'false'"
        data-testid="transcription-no"
        @click="openForm"
      >
        <PencilLine aria-hidden="true" />
        {{ offered ? 'No, type it' : 'No' }}
      </Button>
    </div>

    <!-- "Use suggestion" submits without the form, so its check state and error show here. -->
    <template v-if="!correcting">
      <p v-if="pending" role="status" class="flex items-center gap-1.5 text-sm text-quiet" data-testid="correction-pending">
        <LoaderCircle class="size-3.5 motion-safe:animate-spin" aria-hidden="true" />
        Checking your correction…
      </p>
      <p v-else-if="comment.correctionError" role="alert" class="text-sm text-eosin" data-testid="correction-error">
        {{ comment.correctionError }}
      </p>
    </template>

    <form
      v-if="correcting"
      class="space-y-2"
      data-testid="correction-form"
      @submit.prevent="submit"
      @keydown.escape.stop.prevent="cancel"
    >
      <label :for="inputId" class="block text-xs font-semibold text-quiet">What was said?</label>
      <input
        :id="inputId"
        ref="inputEl"
        v-model="text"
        type="text"
        autocomplete="off"
        :aria-describedby="comment.correctionError ? errorId : undefined"
        :aria-invalid="comment.correctionError ? 'true' : undefined"
        class="block w-full rounded-md border border-frost bg-glass px-2 py-1.5 text-sm text-ink focus-visible:outline-2 focus-visible:outline-offset-1"
        data-testid="correction-input"
      />
      <p
        v-if="pending"
        role="status"
        class="flex items-center gap-1.5 text-sm text-quiet"
        data-testid="correction-pending"
      >
        <LoaderCircle class="size-3.5 motion-safe:animate-spin" aria-hidden="true" />
        Checking your correction…
      </p>
      <p v-else-if="comment.correctionError" :id="errorId" role="alert" class="text-sm text-eosin" data-testid="correction-error">
        {{ comment.correctionError }}
      </p>
      <div class="flex flex-wrap gap-2">
        <Button type="submit" size="sm" :disabled="!canSubmit" data-testid="correction-submit">Submit</Button>
        <Button type="button" size="sm" variant="ghost" :disabled="pending" data-testid="correction-cancel" @click="cancel">
          Cancel
        </Button>
      </div>
    </form>
  </div>
</template>
