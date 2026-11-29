import { API_BASE, PredictError, errorFromResponse, messageFor } from '@/lib/api'

/** How many POST /triage/suggest requests run at once; the rest wait in a queue. */
export const MAX_CONCURRENT_SUGGESTIONS = 4
/** A 200 from /triage/suggest that isn't a suggestion. */
export const SUGGEST_RESPONSE_ERROR_MESSAGE = "Luna's suggestion couldn't be read. Try again."

/** Luna's guess at what was said in a sentence Jev flagged as a possible transcription error. */
export interface TranscriptionSuggestion {
  /** The suggested sentence; equals the quote when `changed` is false. */
  text: string
  changed: boolean
  reason: string
  model: string
}

export type TranscriptionSuggester = (
  req: { turn_id: string; quote: string; context: string[] },
  signal: AbortSignal,
) => Promise<TranscriptionSuggestion>

const abortError = () => new DOMException('The suggestion was aborted.', 'AbortError')
const isAbort = (error: unknown) => error instanceof DOMException && error.name === 'AbortError'
const isObject = (v: unknown): v is Record<string, unknown> => typeof v === 'object' && v !== null && !Array.isArray(v)

/** The suggestion in a /triage/suggest body (`suggestion` becomes `text`), or null if it doesn't have that shape. */
export function parseSuggestion(v: unknown): TranscriptionSuggestion | null {
  if (!isObject(v)) return null
  if (typeof v.suggestion !== 'string' || typeof v.changed !== 'boolean') return null
  if (typeof v.reason !== 'string' || typeof v.model !== 'string') return null
  return { text: v.suggestion, changed: v.changed, reason: v.reason, model: v.model }
}

/**
 * Runs at most `max` tasks at once, first come first served. A queued task whose signal aborts is dropped from the
 * queue and rejects at once with an AbortError, without ever starting; a running task frees its slot when it
 * settles, however it settles. (Same limiter as lib/claimChecker.ts.)
 */
function createLimiter(max: number) {
  let active = 0
  const queue: (() => void)[] = []

  const pump = () => {
    while (active < max && queue.length) queue.shift()!()
  }

  return function run<T>(task: () => Promise<T>, signal: AbortSignal): Promise<T> {
    return new Promise<T>((resolve, reject) => {
      if (signal.aborted) return reject(abortError())
      const onAbort = () => {
        const at = queue.indexOf(begin)
        if (at >= 0) queue.splice(at, 1)
        reject(abortError())
      }
      function begin() {
        signal.removeEventListener('abort', onAbort)
        active++
        let pending: Promise<T>
        try {
          pending = task()
        } catch (error) {
          pending = Promise.reject(error)
        }
        pending.then(resolve, reject).finally(() => {
          active--
          pump()
        })
      }
      signal.addEventListener('abort', onAbort, { once: true })
      queue.push(begin)
      pump()
    })
  }
}

async function postSuggest(
  req: Parameters<TranscriptionSuggester>[0],
  signal: AbortSignal,
  fetchImpl: typeof fetch,
): Promise<TranscriptionSuggestion> {
  let response: Response
  try {
    response = await fetchImpl(`${API_BASE}/triage/suggest`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ turn_id: req.turn_id, quote: req.quote, context: req.context }),
      signal,
    })
  } catch (error) {
    if (isAbort(error) || signal.aborted) throw isAbort(error) ? error : abortError()
    throw new PredictError('network', messageFor('network'))
  }
  if (!response.ok) throw await errorFromResponse(response)
  let payload: unknown
  try {
    payload = await response.json()
  } catch (error) {
    if (isAbort(error)) throw error
    payload = null
  }
  if (signal.aborted) throw abortError()
  const suggestion = parseSuggestion(payload)
  if (!suggestion) throw new PredictError('unknown', SUGGEST_RESPONSE_ERROR_MESSAGE)
  return suggestion
}

/**
 * Asks Luna (POST /api/triage/suggest with `{turn_id, quote, context}`) what a flagged sentence probably said, at
 * most `maxInFlight` requests at once (each suggester made here has its own queue). Rejects with an AbortError when
 * the signal aborts (a queued request never starts), otherwise with a PredictError whose message is readable: lib/api's
 * message for a `{detail, code}` reply, the start-uvicorn message for an unreachable backend, and
 * SUGGEST_RESPONSE_ERROR_MESSAGE for a malformed answer.
 */
export function createHttpSuggester({
  fetchImpl,
  maxInFlight = MAX_CONCURRENT_SUGGESTIONS,
}: { fetchImpl?: typeof fetch; maxInFlight?: number } = {}): TranscriptionSuggester {
  const limit = createLimiter(maxInFlight)
  const doFetch: typeof fetch = fetchImpl ?? ((input, init) => fetch(input, init))
  return (req, signal) => limit(() => postSuggest(req, signal, doFetch), signal)
}

/** The app's suggester: one shared queue, so a review never has more than 4 suggestions in flight. */
export const defaultSuggester: TranscriptionSuggester = createHttpSuggester()
