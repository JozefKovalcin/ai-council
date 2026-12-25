import { useEffect, useState } from 'react'
import { CloudReview } from './CloudReview'
import { providerLabels, type ProviderId } from './history'
import { ClockIcon } from './components/icons'

type Preview = {
  stage: string | null
  provider: ProviderId | null
  model: string | null
  text: string
  elapsed_seconds: number
  cancelling: boolean
  pausing: boolean
  cancellable: boolean
  cloud_review: boolean
}

export function LiveProgress({ id, executionRevision, stageLabel, pausing: savedPausing }: {
  id: string; executionRevision: number; stageLabel: (stage: string) => string; pausing: boolean
}) {
  const [preview, setPreview] = useState<Preview>()
  const [requesting, setRequesting] = useState(false)
  const [cancelRequested, setCancelRequested] = useState(false)
  const [pauseRequested, setPauseRequested] = useState(false)
  const [finished, setFinished] = useState(false)
  const [error, setError] = useState('')

  useEffect(() => {
    const stream = new EventSource(`/api/sessions/${id}/events`)
    stream.addEventListener('progress', (event: MessageEvent<string>) => setPreview(JSON.parse(event.data) as Preview))
    stream.addEventListener('finished', () => {
      stream.close()
      setFinished(true)
      setPreview(undefined)
    })
    return () => stream.close()
  }, [id])

  async function requestAction(action: 'pause' | 'cancel') {
    setRequesting(true)
    setError('')
    try {
      const response = await fetch(`/api/sessions/${id}/${action}?execution_revision=${executionRevision}`, { method: 'POST' })
      if (response.status === 202) {
        if (action === 'pause') setPauseRequested(true)
        else setCancelRequested(true)
      } else if (response.status === 409) {
        setError(`This session cannot ${action === 'pause' ? 'pause' : 'be cancelled'} in its current state.`)
      } else setError(action === 'pause' ? 'Could not request a pause.' : 'Could not request cancellation.')
    } catch {
      setError('The request response was lost. Check the session status before retrying.')
    } finally {
      setRequesting(false)
    }
  }

  const cancelling = cancelRequested || preview?.cancelling
  const pausing = savedPausing || pauseRequested || preview?.pausing
  const actionsDisabled = requesting || cancelling || finished || preview?.cancellable === false
  const stage = preview?.stage

  return (
    <section className="sheet live-sheet" aria-labelledby="live-title">
      <header className="section-heading">
        <h3 id="live-title">Live progress</h3>
        <div className="session-actions">
          <button type="button" className="button quiet" onClick={() => void requestAction('pause')}
            disabled={actionsDisabled || pausing}>Pause session</button>
          <button type="button" className="button danger" onClick={() => void requestAction('cancel')}
            disabled={actionsDisabled}>Cancel session</button>
        </div>
      </header>
      <div className="live-body">
        <div className="live-status-row">
          <p className="live-status" role="status">
            <span className="live-dot" aria-hidden="true" />
            {cancelling ? 'Cancellation requested.' : (pausing ? 'Pausing at the next saved stage.' : (stage ? stageLabel(stage) : 'Session in progress.'))}
          </p>
          {preview && (
            <span className="live-meta mono-meta">
              <ClockIcon />
              <span>Elapsed {preview.elapsed_seconds} s</span>
            </span>
          )}
        </div>
        {preview?.provider && preview.model && !cancelling && (
          <p className="form-note mono-meta">{providerLabels[preview.provider] ?? preview.provider} · {preview.model}</p>
        )}
        {preview?.cloud_review && stage && !cancelling && !pausing && (
          <CloudReview key={stage} session={id} stage={stage} elapsed={preview.elapsed_seconds} />
        )}
        {preview?.text && !cancelling && (
          <div className="live-preview">
            <p className="eyebrow">Provisional output</p>
            <pre className="plain-text">{preview.text}</pre>
          </div>
        )}
        {error && <p className="coverage-note" data-severity="err" role="alert">{error}</p>}
      </div>
    </section>
  )
}
