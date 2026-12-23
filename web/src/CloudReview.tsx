import { useState } from 'react'
import { providerLabels, useHistoryRequest } from './history'

type CloudPreview = {
  id: string
  stage: string
  prompt: string
  attempt: number
  limit: number
  expires_after_seconds: number
  provider?: string
  destination: string
  model: string
  reasoning_effort: string | null
}

export function CloudReview({ session, stage, elapsed }: { session: string; stage: string; elapsed: number }) {
  const [retry, setRetry] = useState(0)
  const [submitting, setSubmitting] = useState(false)
  const [approved, setApproved] = useState(false)
  const [error, setError] = useState('')
  const endpoint = `/api/sessions/${session}/cloud-preview`
  const result = useHistoryRequest<CloudPreview>(endpoint, retry)
  const preview = result && 'data' in result && result.data.stage === stage ? result.data : undefined
  const remaining = preview ? Math.max(0, preview.expires_after_seconds - elapsed) : 0

  async function approve(value: CloudPreview) {
    setSubmitting(true)
    setError('')
    try {
      const response = await fetch(`${endpoint}/${value.id}/approve`, { method: 'POST' })
      if (response.status === 202) setApproved(true)
      else if (response.status === 409) setError('This preview is no longer available for approval.')
      else setError('The approval request failed.')
    } catch {
      setError('The approval response was lost. Check the session status before retrying.')
    } finally {
      setSubmitting(false)
    }
  }

  const label = providerLabels[preview?.provider ?? 'codex'] ?? (preview?.provider ?? 'Codex')

  return (
    <section className="cloud-review" aria-labelledby="cloud-review-title">
      <h3 id="cloud-review-title">Review {label} payload</h3>
      {preview ? (
        <>
          <p className="form-note">{preview.destination} · Request {preview.attempt} of {preview.limit}</p>
          <p className="form-note">{preview.model}{preview.reasoning_effort && ` · ${preview.reasoning_effort} reasoning effort`}</p>
          <p className="form-note">Approval expires in {remaining} s.</p>
          <pre className="plain-text" aria-label={`Exact ${label} payload`} tabIndex={0} dir="ltr">{preview.prompt}</pre>
          <button type="button" className="button" disabled={submitting || approved || remaining === 0}
            onClick={() => void approve(preview)}>
            {approved ? 'Approval recorded' : `Approve and send to ${label}`}
          </button>
        </>
      ) : result ? (
        <div className="form-message">
          <p>Could not load this preview.</p>
          <button type="button" className="button quiet" onClick={() => setRetry((count) => count + 1)}>Reload preview</button>
        </div>
      ) : <p className="form-note" role="status">Loading preview…</p>}
      {error && <p className="coverage-note" role="alert">{error}</p>}
    </section>
  )
}
