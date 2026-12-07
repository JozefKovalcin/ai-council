import { useEffect, useState } from 'react'
import { CloudReview } from './CloudReview'

type Preview = {
  stage: string | null
  text: string
  elapsed_seconds: number
  cancelling: boolean
  cancellable: boolean
  cloud_review: boolean
}

export function LiveProgress({ id, stages }: { id: string; stages: Record<string, string> }) {
  const [preview, setPreview] = useState<Preview>()
  const [requesting, setRequesting] = useState(false)
  const [cancelRequested, setCancelRequested] = useState(false)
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

  async function cancel() {
    setRequesting(true)
    setError('')
    try {
      const response = await fetch(`/api/sessions/${id}/cancel`, { method: 'POST' })
      if (response.status === 202) setCancelRequested(true)
      else if (response.status === 409) setError('This session is no longer cancellable. Refresh to see its status.')
      else setError('Could not request cancellation.')
    } catch {
      setError('The cancellation response was lost. Check the session status before retrying.')
    } finally {
      setRequesting(false)
    }
  }

  const cancelling = cancelRequested || preview?.cancelling
  const stage = preview?.stage

  return (
    <section className="sheet live-sheet" aria-labelledby="live-title">
      <header className="section-heading">
        <h3 id="live-title">Live progress</h3>
        <button type="button" className="button" onClick={() => void cancel()}
          disabled={requesting || cancelling || finished || preview?.cancellable === false}>
          Cancel session
        </button>
      </header>
      <div className="live-body">
        <p className="live-status" role="status">
          {cancelling ? 'Cancellation requested.' : (stage ? stages[stage] ?? stage : 'Session in progress.')}
        </p>
        {preview && <p className="form-note">Elapsed {preview.elapsed_seconds} s</p>}
        {preview?.cloud_review && stage && !cancelling && (
          <CloudReview key={stage} session={id} stage={stage} elapsed={preview.elapsed_seconds} />
        )}
        {preview?.text && !cancelling && (
          <div className="live-preview">
            <p className="form-note">Provisional output</p>
            <pre className="plain-text">{preview.text}</pre>
          </div>
        )}
        {error && <p className="coverage-note" role="alert">{error}</p>}
      </div>
    </section>
  )
}
