import { useState } from 'react'
import { useHistoryRequest } from './history'

type FailedAgent = {
  stage: string
  model: string
  agent_slot: string
  attempt_id: number
  state_revision: number
  execution_revision: number
}

export function FailedAgentReplacement({ id, stageLabel, onChanged }: {
  id: string; stageLabel: (stage: string) => string; onChanged: () => void
}) {
  const [open, setOpen] = useState(false)
  const [revision, setRevision] = useState(0)
  const [model, setModel] = useState('')
  const [submitting, setSubmitting] = useState(false)
  const [started, setStarted] = useState(false)
  const [error, setError] = useState('')
  const endpoint = `/api/sessions/${id}/failed-agent-replacement`
  const review = useHistoryRequest<FailedAgent>(open ? endpoint : null, revision)
  const inventory = useHistoryRequest<string[]>(open ? '/api/models' : null, revision)
  const failed = review && 'data' in review ? review.data : undefined
  const replacements = inventory && 'data' in inventory
    ? [...new Set(inventory.data)].filter((tag) => tag !== failed?.model)
    : []
  const loadError = (review && 'error' in review) || (inventory && 'error' in inventory)
  const canStart = Boolean(failed && replacements.includes(model) && !submitting && !started && !error)

  function refreshReview() {
    setModel('')
    setError('')
    setRevision((value) => value + 1)
  }

  async function startReplacement() {
    if (!failed || !canStart) return
    setSubmitting(true)
    try {
      const response = await fetch(endpoint, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          stage: failed.stage,
          model,
          attempt_id: failed.attempt_id,
          state_revision: failed.state_revision,
          execution_revision: failed.execution_revision,
        }),
      })
      if (response.status !== 202) {
        const body = await response.json().catch(() => null) as { detail?: unknown } | null
        const detail = response.status < 500 && typeof body?.detail === 'string'
          ? body.detail.slice(0, 240)
          : 'Could not confirm the replacement. Refresh the review before retrying.'
        setError(detail)
        return
      }
      setStarted(true)
      onChanged()
    } catch {
      setError('Could not confirm the replacement. Refresh the review before retrying.')
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <details className="sheet rerun-preview" onToggle={(event) => {
      const expanded = event.currentTarget.open
      if (expanded && !open && !submitting && !started) refreshReview()
      setOpen(expanded)
    }}>
      <summary>Replace failed agent</summary>
      {open && <section aria-label="Failed agent replacement" className="run-form rerun-results">
        {!loadError && (!review || !inventory) && <p className="message" role="status">Loading replacement details…</p>}
        {loadError && <p className="message" role="alert">Could not load the failed stage or installed models.</p>}
        {failed && <div>
          <p><strong>{stageLabel(failed.stage)}</strong></p>
          <p className="form-note mono-meta">{failed.agent_slot.replaceAll('-', ' ')} · {failed.model}</p>
          <p className="message">The new execution reuses earlier saved stages and draws from this session’s remaining Ollama calls.</p>
        </div>}
        {failed && inventory && 'data' in inventory && (replacements.length ? (
          <label>Replacement model
            <select value={model} disabled={submitting || started || Boolean(error)}
              onChange={(event) => setModel(event.currentTarget.value)}>
              <option value="">Select an installed model</option>
              {replacements.map((tag) => <option key={tag} value={tag}>{tag}</option>)}
            </select>
          </label>
        ) : <p className="message">No other installed Ollama models are available.</p>)}
        {error && <p className="message" role="alert">{error}</p>}
        <div className="session-actions">
          {(loadError || error) && <button className="button quiet" type="button" onClick={refreshReview}>
            Refresh replacement details
          </button>}
          {failed && replacements.length > 0 && <button className="button" type="button" disabled={!canStart}
            onClick={() => void startReplacement()}>
            {started ? 'Replacement started' : submitting ? 'Starting replacement…' : 'Start replacement'}
          </button>}
        </div>
      </section>}
    </details>
  )
}
