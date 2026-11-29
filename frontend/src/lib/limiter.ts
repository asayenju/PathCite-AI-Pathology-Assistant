export const isAbort = (error: unknown): boolean => error instanceof DOMException && error.name === 'AbortError'

/**
 * Runs at most `max` tasks at once, first come first served. A queued task whose signal aborts is dropped from the
 * queue and rejects at once with `abortError()`, without ever starting; a running task frees its slot when it
 * settles, however it settles. Each limiter has its own queue.
 */
export function createLimiter(max: number, abortError: () => DOMException) {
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
