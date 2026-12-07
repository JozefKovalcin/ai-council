import { StrictMode, useState } from 'react'
import { createRoot } from 'react-dom/client'
import type { Checkpoint, Coverage, Session, SessionDetail } from './history'
import { useHistoryRequest, useHistoryRoute } from './history'
import { NewSession } from './NewSession'
import { LiveProgress } from './LiveProgress'
import './style.css'

const stages: Record<string, string> = {
  ollama_proposal: 'Local proposal',
  codex_proposal: 'Codex proposal',
  cross_examination: 'Cross-examination',
  rebuttal: 'Rebuttal',
  revision: 'Proposal revision',
  synthesis: 'Synthesis',
  final_verification: 'Final verification',
}
const providers: Record<string, string> = { ollama: 'Ollama', codex: 'Codex', system: 'Workflow' }
const dateFormat = new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'short' })
const duration = new Intl.NumberFormat(undefined, { maximumFractionDigits: 3 })
const isRunning = (item: SessionDetail) => item.status === 'running'
const detailStatus = (item: SessionDetail) => item.recovery_required ? 'recovery needed' : item.status

function taskTitle(task: string) {
  const line = task.trim().split(/\r?\n/, 1)[0]
  return line.length > 110 ? `${line.slice(0, 109)}…` : line || 'Untitled session'
}

function sessionDate(created: string) {
  const date = new Date(`${created.replace(' ', 'T')}Z`)
  return Number.isNaN(date.getTime()) ? created : dateFormat.format(date)
}

function Status({ value }: { value: string }) {
  return <span className="status" data-status={value}>{value.replaceAll('_', ' ')}</span>
}

function CoverageReport({ report }: { report: Coverage }) {
  return (
    <section className="sheet" aria-labelledby="coverage-title">
      <header className="section-heading">
        <h3 id="coverage-title">Final coverage</h3>
        <Status value={report.status} />
      </header>
      {report.unresolved_targets.length > 0 && (
        <p className="coverage-note">Open targets <strong>{report.unresolved_targets.join(', ')}</strong></p>
      )}
      <ul className="assessment-list">
        {report.assessments.map((entry) => (
          <li key={entry.target_id}>
            <header><strong>{entry.kind === 'task' ? 'Original task' : entry.target_id}</strong><Status value={entry.status} /></header>
            <p>{entry.reason}</p>
            {entry.quote && <blockquote>{entry.quote}</blockquote>}
          </li>
        ))}
      </ul>
    </section>
  )
}

function Prompt({ text, complete }: { text: string; complete: boolean }) {
  const [feedback, setFeedback] = useState('')

  async function copy() {
    try {
      await navigator.clipboard.writeText(text)
      setFeedback('Copied')
    } catch {
      setFeedback('Clipboard unavailable. Select the text to copy it.')
    }
  }

  return (
    <section className="sheet prompt-sheet" aria-labelledby="prompt-title">
      <header className="section-heading">
        <h3 id="prompt-title">{complete ? 'Final prompt' : 'Saved synthesis'}</h3>
        <button type="button" className="button" onClick={copy}>Copy prompt</button>
      </header>
      {!complete && <p className="message">Final verification has yet to be saved.</p>}
      <pre className="plain-text">{text}</pre>
      <span className="copy-feedback" role="status">{feedback}</span>
    </section>
  )
}

function SavedCheckpoint({ step, stale }: { step: Checkpoint; stale: boolean }) {
  return (
    <li>
      <details>
        <summary>
          <span>{stages[step.stage] ?? step.stage}</span>
          <span className="step-meta">
            {step.provider && (providers[step.provider] ?? step.provider)}
            {step.seconds !== null && step.provider !== 'system' && ` • ${duration.format(step.seconds)} s`}
            {stale && ' • Older revision'}
          </span>
        </summary>
        {step.model && <p className="message">{step.model}</p>}
        <pre className="plain-text">{step.text}</pre>
        {step.usage && Object.keys(step.usage).length > 0 && (
          <dl className="usage">
            {Object.entries(step.usage).map(([name, value]) => (
              <div key={name}><dt>{name.replaceAll('_', ' ')}</dt><dd>{value.toLocaleString()}</dd></div>
            ))}
          </dl>
        )}
      </details>
    </li>
  )
}

function SessionView({ item }: { item: SessionDetail }) {
  const prompt = item.final ?? item.steps.find((step) => step.stage === 'synthesis')?.text
  const title = taskTitle(item.task)

  return (
    <>
      <header className="detail-heading">
        <div className="detail-meta"><span>{item.mode === 'hybrid' ? 'Hybrid run' : 'Local run'}</span><Status value={detailStatus(item)} /><span>{sessionDate(item.created_at)}</span></div>
        <h2>{title}</h2>
        <p className="model-line">{[item.local_model, item.codex_model].filter(Boolean).join(' + ')}</p>
        {item.cloud_budget && <p className="form-note">Codex attempts {item.cloud_budget.attempted_stages.length} / {item.cloud_budget.limit}</p>}
        {title !== item.task.trim() && (
          <details className="task-details"><summary>Original task</summary><p className="plain-text">{item.task}</p></details>
        )}
      </header>
      {isRunning(item) && !item.recovery_required && (item.live
        ? <LiveProgress id={item.id} stages={stages} />
        : <p className="run-progress" role="status">Session in progress. Saved stages update automatically.</p>)}
      {item.recovery_required && <p className="coverage-note stale" role="alert">The previous browser run stopped before its final status could be saved.</p>}
      {item.approval_expired && <p className="coverage-note stale">Codex approval expired.</p>}
      {item.mode === 'local' && item.stale_stages.length === 0 && (item.recovery_required || ['failed', 'interrupted', 'cancelled'].includes(item.status)) && (
        <p className="coverage-note stale">To continue from saved stages, run <code>python -m ai_council resume {item.id}</code> from PowerShell.</p>
      )}
      {item.stale_stages.length > 0 && <p className="coverage-note stale">Requirements changed after this run. Saved results reflect the earlier revision.</p>}
      {prompt && <Prompt text={prompt} complete={item.final !== null} />}
      {item.final_verification && <CoverageReport report={item.final_verification} />}
      <section className="checkpoints" aria-labelledby="checkpoints-title">
        <h3 id="checkpoints-title">Saved stages <span>{item.steps.length}</span></h3>
        {item.steps.length === 0 && <p className="message">This session has no saved stages yet.</p>}
        <ol>
          {item.steps.map((step) => <SavedCheckpoint key={step.stage} step={step} stale={item.stale_stages.includes(step.stage)} />)}
        </ol>
      </section>
    </>
  )
}

function App() {
  const [query, setQuery] = useState('')
  const [reload, setReload] = useState(0)
  const [theme, setTheme] = useState<'light' | 'dark' | 'system'>('system')
  const history = useHistoryRequest<Session[]>('/api/sessions', reload)
  const sessions = history && 'data' in history ? history.data : []
  const route = useHistoryRoute()
  const creating = route === 'new'
  const id = creating ? undefined : (route ?? sessions[0]?.id)
  const detail = useHistoryRequest<SessionDetail>(id ? `/api/sessions/${id}` : null, reload, isRunning)
  const active = detail && 'data' in detail ? detail.data : undefined
  const filter = query.trim().toLocaleLowerCase()
  const matching = sessions.filter((row) => row.task.toLocaleLowerCase().includes(filter))

  function focusDetail() {
    document.getElementById('session-detail')?.focus()
  }

  function showStarted(session: string) {
    window.location.hash = `session/${session}`
    setQuery('')
    setReload((count) => count + 1)
  }

  return (
    <div className="app-shell" data-theme={theme}>
      <header className="topbar">
        <div className="brand"><span className="brand-mark" aria-hidden="true" />AI Council</div>
        <div className="top-actions">
          <a className="button new-link" href="#new" aria-current={creating ? 'location' : undefined} onClick={focusDetail}>New session</a>
          <label className="theme-label">Theme
          <select value={theme} onChange={(event) => {
            const value = event.currentTarget.value
            if (value === 'light' || value === 'dark' || value === 'system') setTheme(value)
          }}>
            <option value="system">System</option><option value="light">Light</option><option value="dark">Dark</option>
          </select>
          </label>
        </div>
      </header>
      <div className="workspace">
        <aside className="history" aria-labelledby="history-title">
          <div className="history-heading">
            <h1 id="history-title">Session history</h1>
            <button type="button" className="button quiet" onClick={() => setReload((count) => count + 1)}>Refresh</button>
          </div>
          <label className="sr-only" htmlFor="search">Search recent sessions</label>
          <input id="search" className="search" type="search" value={query} onChange={(event) => setQuery(event.target.value)} placeholder="Search recent sessions" />
          {!history && <p className="message" role="status">Loading sessions…</p>}
          {history && 'error' in history && <p className="message" role="alert">{history.error} Try refreshing.</p>}
          {history && 'data' in history && (
            <nav aria-label="Recent sessions">
              <p className="list-count">{filter ? `${matching.length} of ${sessions.length} recent sessions` : `${sessions.length} recent sessions`}</p>
              <ul>
                {matching.map((row) => (
                  <li key={row.id}>
                    <a className="session-link" href={`#session/${row.id}`} aria-current={row.id === id ? 'location' : undefined} onClick={focusDetail}>
                      <strong>{taskTitle(row.task)}</strong>
                      <span className="session-meta"><span>{row.mode === 'hybrid' ? 'Hybrid' : 'Local'}</span><Status value={active?.id === row.id ? detailStatus(active) : row.status} /></span>
                      <span className="saved-at">{sessionDate(row.created_at)}</span>
                    </a>
                  </li>
                ))}
              </ul>
              {filter && matching.length === 0 && <p className="message">No matching sessions.</p>}
            </nav>
          )}
        </aside>
        <main className="detail" id="session-detail" tabIndex={-1} aria-label="Session detail">
          {creating && <NewSession onStarted={showStarted} />}
          {id && !detail && <p className="message" role="status">Loading session…</p>}
          {detail && 'error' in detail && <p className="message" role="alert">{detail.error}</p>}
          {detail && 'data' in detail && <SessionView key={detail.data.id} item={detail.data} />}
          {!creating && !id && history && 'data' in history && (
            <div className="empty">
              <h2>No saved sessions yet</h2>
              <p>Start a new session to see its results here.</p>
            </div>
          )}
        </main>
      </div>
    </div>
  )
}

createRoot(document.getElementById('root')!).render(<StrictMode><App /></StrictMode>)
