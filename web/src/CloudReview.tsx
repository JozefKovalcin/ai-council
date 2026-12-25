import { useState } from 'react'
import { providerLabels, useHistoryRequest } from './history'
import { IconCloudGate } from './components/icons'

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
      <div className="cloud-review-header">
        <h3 id="cloud-review-title" className="cloud-review-title">
          <IconCloudGate size={17} />
          <span>Review {label} payload</span>
        </h3>
        {preview && (
          <span className="status" data-status={approved ? 'complete' : 'pending_authorization'}>
            {approved ? 'Approved' : 'Approval required'}
          </span>
        )}
      </div>
      {preview ? (
        <>
          <div className="cloud-review-meta">
            <span>{preview.destination} · Request {preview.attempt} of {preview.limit}</span>
            <span className="mono-meta">
              {preview.model}{preview.reasoning_effort && ` · ${preview.reasoning_effort} reasoning effort`}
            </span>
          </div>
          <div className="consent-timer-row">
            <p className="form-note">Approval expires in {remaining} s.</p>
          </div>
          <progress
            className="consent-progress"
            value={remaining}
            max={preview.expires_after_seconds || 120}
            aria-label="Approval window remaining"
          />
          <pre className="plain-text" aria-label={`Exact ${label} payload`} tabIndex={0} dir="ltr">{preview.prompt}</pre>
          <div className="cloud-review-actions">
            <button type="button" className="button" disabled={submitting || approved || remaining === 0}
              onClick={() => void approve(preview)}>
              {approved ? 'Approval recorded' : `Approve and send to ${label}`}
            </button>
          </div>
        </>
      ) : result ? (
        <div className="form-message">
          <p>Could not load this preview.</p>
          <button type="button" className="button quiet" onClick={() => setRetry((count) => count + 1)}>Reload preview</button>
        </div>
      ) : <p className="form-note" role="status">Loading preview…</p>}
      {error && <p className="coverage-note" data-severity="err" role="alert">{error}</p>}
    </section>
  )
}
