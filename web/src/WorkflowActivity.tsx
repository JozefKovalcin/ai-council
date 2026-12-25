import { useEffect, useState } from 'react'

const eventLabels = new Map([
  ['session_started', 'Execution started'],
  ['rerun_started', 'Rerun started'],
  ['session_resumed', 'Execution resumed'],
  ['pause_requested', 'Pause requested'],
  ['session_paused', 'Execution paused'],
  ['session_cancelled', 'Execution cancelled'],
  ['session_failed', 'Execution failed'],
  ['session_interrupted', 'Execution interrupted'],
  ['stage_completed', 'Stage saved'],
])

const timestampFormat = new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'medium' })
const recentEventLimit = 30

type WorkflowEvent = {
  id: string
  execution_revision: number
  kind: string
  stage: string | null
  status: string
  created_at: string
}

type ActivityProps = { id: string; stageLabel: (stage: string) => string }
type Connection = 'loading' | 'open' | 'reconnecting' | 'finished' | 'failed'

function ActivityStream({ id, stageLabel }: ActivityProps) {
  const [attempt, setAttempt] = useState(0)
  const [connection, setConnection] = useState<Connection>('loading')
  const [events, setEvents] = useState<WorkflowEvent[]>([])

  useEffect(() => {
    const stream = new EventSource(`/api/sessions/${id}/events`)
    stream.addEventListener('open', () => setConnection('open'))
    stream.addEventListener('workflow', (event: MessageEvent<string>) => {
      try {
        const saved = JSON.parse(event.data) as Omit<WorkflowEvent, 'id'> | null
        if (!saved || !event.lastEventId || !eventLabels.has(saved.kind) ||
          !Number.isInteger(saved.execution_revision) || typeof saved.created_at !== 'string' ||
          (saved.stage !== null && typeof saved.stage !== 'string')) return
        const item = { ...saved, id: event.lastEventId }
        setEvents((current) => current.some((entry) => entry.id === item.id)
          ? current
          : [item, ...current].slice(0, recentEventLimit))
      } catch {
        // A malformed event should not discard the rest of the session history.
      }
    })
    stream.addEventListener('finished', () => {
      stream.close()
      setConnection('finished')
    })
    stream.addEventListener('error', () => {
      setConnection(stream.readyState === EventSource.CLOSED ? 'failed' : 'reconnecting')
    })
    return () => stream.close()
  }, [id, attempt])

  const showRevisions = events.some((event) => event.execution_revision > 1)

  function retry() {
    setEvents([])
    setConnection('loading')
    setAttempt((count) => count + 1)
  }

  return (
    <section aria-label="Workflow events">
      {connection === 'failed' && <div className="disclosure-body form-message">
        <p role="alert">Could not load workflow events.</p>
        <button className="button quiet" type="button" onClick={retry}>Retry activity</button>
      </div>}
      {connection === 'reconnecting' && <p className="disclosure-body message" role="status">Reconnecting to workflow events…</p>}
      {!events.length && (connection === 'loading' || connection === 'open') &&
        <p className="disclosure-body message" role="status">Loading workflow events…</p>}
      {!events.length && connection === 'finished' && <p className="disclosure-body message">No saved workflow events.</p>}
      {events.length > 0 && <ol className="assessment-list">
        {events.map((event) => {
          const dateTime = event.created_at.replace(' ', 'T') + 'Z'
          const timestamp = new Date(dateTime)
          return (
            <li key={event.id}>
              <header>
                <strong>{eventLabels.get(event.kind)}{event.stage && ` · ${stageLabel(event.stage)}`}</strong>
                {Number.isFinite(timestamp.getTime()) &&
                  <time className="form-note mono-meta" dateTime={dateTime}>{timestampFormat.format(timestamp)}</time>}
              </header>
              {(showRevisions || event.status === 'complete') && <p className="form-note">
                {showRevisions && `Revision ${event.execution_revision}`}
                {showRevisions && event.status === 'complete' && ' · '}
                {event.status === 'complete' && 'Execution complete'}
              </p>}
            </li>
          )
        })}
      </ol>}
    </section>
  )
}

export function WorkflowActivity({ id, stageLabel, status }: ActivityProps & { status?: string }) {
  const [open, setOpen] = useState(false)

  return (
    <details className="sheet rerun-preview" onToggle={(event) => setOpen(event.currentTarget.open)}>
      <summary>Workflow activity</summary>
      {open && <ActivityStream key={`${id}:${status ?? ''}`} id={id} stageLabel={stageLabel} />}
    </details>
  )
}
