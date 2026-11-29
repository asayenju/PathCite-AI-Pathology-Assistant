import { describe, expect, it, vi } from 'vitest'
import { MESSAGE_CODES, PredictError, messageFor } from './api'
import {
  MAX_CONCURRENT_SUGGESTIONS,
  SUGGEST_RESPONSE_ERROR_MESSAGE,
  createHttpSuggester,
  defaultSuggester,
  parseSuggestion,
} from './transcriptionSuggester'

const req = { turn_id: 't1', quote: 'The growth in your sigmoid colin is small.', context: ['Earlier turn.'] }
const body = {
  suggestion: 'The growth in your sigmoid colon is small.',
  changed: true,
  reason: 'colin → colon',
  model: 'gpt-6-luna',
}
const suggestion = { text: body.suggestion, changed: true, reason: body.reason, model: body.model }

const json = (data: unknown, status = 200) =>
  new Response(JSON.stringify(data), { status, headers: { 'Content-Type': 'application/json' } })

interface FetchCall {
  url: string
  init: RequestInit
  resolve: (r: Response) => void
  reject: (e: unknown) => void
}

/** A fetch the test settles by hand. Each call is recorded; an abort rejects it with an AbortError, like fetch. */
function manualFetch() {
  const calls: FetchCall[] = []
  const fetchImpl = vi.fn(
    (url: string, init: RequestInit) =>
      new Promise<Response>((resolve, reject) => {
        const signal = init.signal!
        if (signal.aborted) return reject(new DOMException('aborted', 'AbortError'))
        signal.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError')), { once: true })
        calls.push({ url, init, resolve, reject })
      }),
  )
  return { fetchImpl: fetchImpl as unknown as typeof fetch, spy: fetchImpl, calls }
}

const reqN = (n: number) => ({ turn_id: `t${n}`, quote: `sentence ${n}`, context: [] })
const turnOf = (c: FetchCall) => JSON.parse(c.init.body as string).turn_id
const live = () => new AbortController().signal

describe('parseSuggestion', () => {
  it('maps suggestion to text', () => {
    expect(parseSuggestion(body)).toEqual(suggestion)
  })

  it.each([
    ['a non-object', 'nope'],
    ['null', null],
    ['an array', [body]],
    ['missing suggestion', { ...body, suggestion: undefined }],
    ['a non-string suggestion', { ...body, suggestion: 3 }],
    ['missing changed', { ...body, changed: undefined }],
    ['a non-boolean changed', { ...body, changed: 'true' }],
    ['missing reason', { ...body, reason: undefined }],
    ['a non-string reason', { ...body, reason: null }],
    ['missing model', { ...body, model: undefined }],
    ['a non-string model', { ...body, model: 1 }],
  ])('rejects %s', (_label, value) => {
    expect(parseSuggestion(value)).toBeNull()
  })
})

describe('createHttpSuggester', () => {
  it('posts the request as JSON to /api/triage/suggest and returns the suggestion', async () => {
    const fetchImpl = vi.fn(async () => json(body))
    const suggest = createHttpSuggester({ fetchImpl: fetchImpl as unknown as typeof fetch })
    await expect(suggest(req, live())).resolves.toEqual(suggestion)
    const [url, init] = fetchImpl.mock.calls[0] as unknown as [string, RequestInit]
    expect(url).toBe('/api/triage/suggest')
    expect(init.method).toBe('POST')
    expect(new Headers(init.headers).get('Content-Type')).toBe('application/json')
    expect(JSON.parse(init.body as string)).toEqual(req)
  })

  it('the default suggester is an HTTP suggester', () => {
    expect(typeof defaultSuggester).toBe('function')
  })

  it.each([
    [503, 'suggest_unavailable'],
    [429, 'suggest_rate_limited'],
    [502, 'suggest_upstream_error'],
    [422, 'invalid_suggest_request'],
  ])('maps %i %s through messageFor', async (status, code) => {
    const fetchImpl = async () => json({ detail: 'raw backend detail', code }, status)
    const error = await createHttpSuggester({ fetchImpl })(req, live()).catch((e) => e)
    expect(error).toBeInstanceOf(PredictError)
    expect(error.code).toBe(code)
    expect(MESSAGE_CODES).toContain(code)
    expect(error.message).toBe(messageFor(code))
    expect(error.message).not.toContain('raw backend detail')
  })

  it('rejects a malformed 200 with a readable PredictError', async () => {
    const fetchImpl = async () => json({ suggestion: 'x' })
    const error = await createHttpSuggester({ fetchImpl })(req, live()).catch((e) => e)
    expect(error).toBeInstanceOf(PredictError)
    expect(error.message).toBe(SUGGEST_RESPONSE_ERROR_MESSAGE)
  })

  it('rejects a non-JSON 200 with a readable PredictError', async () => {
    const fetchImpl = async () => new Response('<html>', { status: 200 })
    const error = await createHttpSuggester({ fetchImpl })(req, live()).catch((e) => e)
    expect(error).toBeInstanceOf(PredictError)
    expect(error.message).toBe(SUGGEST_RESPONSE_ERROR_MESSAGE)
  })

  it('reports an unreachable backend when fetch fails', async () => {
    const fetchImpl = async () => {
      throw new TypeError('Failed to fetch')
    }
    const error = await createHttpSuggester({ fetchImpl })(req, live()).catch((e) => e)
    expect(error).toMatchObject({ code: 'network', message: messageFor('network') })
  })

  it('rejects at once with an AbortError, without fetching, when the signal is already aborted', async () => {
    const { fetchImpl, spy } = manualFetch()
    const controller = new AbortController()
    controller.abort()
    await expect(createHttpSuggester({ fetchImpl })(req, controller.signal)).rejects.toMatchObject({
      name: 'AbortError',
    })
    expect(spy).not.toHaveBeenCalled()
  })

  it('rejects with an AbortError when aborted while the request runs', async () => {
    const { fetchImpl, calls } = manualFetch()
    const controller = new AbortController()
    const pending = createHttpSuggester({ fetchImpl })(req, controller.signal)
    expect(calls).toHaveLength(1)
    controller.abort()
    const error = await pending.catch((e) => e)
    expect(error).toBeInstanceOf(DOMException)
    expect(error.name).toBe('AbortError')
  })

  it(`runs at most ${MAX_CONCURRENT_SUGGESTIONS} at once; the 5th starts when one settles`, async () => {
    expect(MAX_CONCURRENT_SUGGESTIONS).toBe(4)
    const { fetchImpl, calls } = manualFetch()
    const suggest = createHttpSuggester({ fetchImpl })
    const results = [1, 2, 3, 4, 5].map((n) => suggest(reqN(n), live()))
    await Promise.resolve()
    expect(calls.map(turnOf)).toEqual(['t1', 't2', 't3', 't4'])

    calls[1]!.resolve(json(body))
    await expect(results[1]).resolves.toEqual(suggestion)
    await vi.waitFor(() => expect(calls).toHaveLength(5))
    expect(turnOf(calls[4]!)).toBe('t5')
    for (const i of [0, 2, 3, 4]) calls[i]!.resolve(json(body))
    await Promise.all(results)
  })

  it('honours maxInFlight', async () => {
    const { fetchImpl, calls } = manualFetch()
    const suggest = createHttpSuggester({ fetchImpl, maxInFlight: 1 })
    const results = [1, 2].map((n) => suggest(reqN(n), live()))
    await Promise.resolve()
    expect(calls).toHaveLength(1)
    calls[0]!.reject(new TypeError('Failed to fetch'))
    await expect(results[0]).rejects.toMatchObject({ code: 'network' })
    await vi.waitFor(() => expect(calls).toHaveLength(2))
    calls[1]!.resolve(json(body))
    await results[1]
  })

  it('an aborted queued call rejects at once and never fetches; the next one takes the slot', async () => {
    const { fetchImpl, spy, calls } = manualFetch()
    const suggest = createHttpSuggester({ fetchImpl })
    const running = [1, 2, 3, 4].map((n) => suggest(reqN(n), live()))
    const queuedController = new AbortController()
    const queued = suggest(reqN(5), queuedController.signal)
    const last = suggest(reqN(6), live())

    queuedController.abort()
    await expect(queued).rejects.toMatchObject({ name: 'AbortError' })
    expect(calls).toHaveLength(4)

    calls[0]!.resolve(json(body))
    await running[0]
    await vi.waitFor(() => expect(calls).toHaveLength(5))
    expect(turnOf(calls[4]!)).toBe('t6')
    for (const c of calls.slice(1)) c.resolve(json(body))
    await Promise.all([...running, last])
    expect(spy).toHaveBeenCalledTimes(5)
  })
})
