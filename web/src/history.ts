import { useEffect, useState } from 'react'

export type Session = {
  id: string
  task: string
  mode: string
  status: string
  local_model: string | null
  codex_model: string | null
  created_at: string
}

export type Checkpoint = {
  stage: string
  text: string
  provider: string | null
  model: string | null
  seconds: number | null
  usage: Record<string, number> | null
}

type Assessment = {
  target_id: string
  kind: 'task' | 'requirement' | 'finding'
  status: 'covered' | 'partial' | 'unresolved'
  reason: string
  quote: string
}

export type Coverage = {
  status: 'covered' | 'unresolved'
  assessments: Assessment[]
  unresolved_targets: string[]
}

export type SessionDetail = Session & {
  final: string | null
  steps: Checkpoint[]
  final_verification: Coverage | null
  stale_stages: string[]
}

type LoadResult<T> = { data: T } | { error: string }

export function useHistoryRequest<T>(url: string | null, revision: number) {
  const [response, setResponse] = useState<{ url: string; revision: number; result: LoadResult<T> }>()

  useEffect(() => {
    if (!url) return
    const request = new AbortController()
    async function load(path: string) {
      try {
        const reply = await fetch(path, { signal: request.signal })
        if (!reply.ok) {
          throw new Error(reply.status === 404 ? 'Session not found.' : 'Session data is unavailable.')
        }
        const data: T = await reply.json()
        if (!request.signal.aborted) setResponse({ url: path, revision, result: { data } })
      } catch (error) {
        if (!request.signal.aborted) {
          const message = error instanceof Error ? error.message : 'Session data is unavailable.'
          setResponse({ url: path, revision, result: { error: message } })
        }
      }
    }
    void load(url)
    return () => request.abort()
  }, [url, revision])

  if (response?.url === url && response.revision === revision) return response.result
}

function sessionFromHash() {
  return /^#session\/([a-f0-9]{32})$/.exec(window.location.hash)?.[1]
}

export function useSelectedSession() {
  const [session, select] = useState(sessionFromHash)
  useEffect(() => {
    const sync = () => select(sessionFromHash())
    window.addEventListener('hashchange', sync)
    return () => window.removeEventListener('hashchange', sync)
  }, [])
  return session
}
