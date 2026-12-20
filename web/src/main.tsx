import { StrictMode, useState } from 'react'
import { createRoot } from 'react-dom/client'
import type { Checkpoint, Coverage, Session, SessionDetail } from './history'
import { useHistoryRequest, useHistoryRoute } from './history'
import { NewSession } from './NewSession'
import { AgentManager } from './AgentManager'
import { ModelManager } from './ModelManager'
import { ProjectContext } from './ProjectContext'
import { LiveProgress } from './LiveProgress'
import { RegistryWorkspace } from './Registry'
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
const isRunning = (item: SessionDetail) => item.status === 'running' || item.status === 'pausing'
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

const exportExtensions = { markdown: 'md', text: 'txt', json: 'json' } as const
type ExportFormat = keyof typeof exportExtensions

function SessionExport({ sessionId }: { sessionId: string }) {
  const [format, setFormat] = useState<ExportFormat>('markdown')
  const [status, setStatus] = useState<'idle' | 'downloading' | 'error'>('idle')

  async function download() {
    setStatus('downloading')
    try {
      const response = await fetch(`/api/sessions/${sessionId}/export?format=${format}`)
      if (!response.ok) throw new Error('Export failed')
      const url = URL.createObjectURL(await response.blob())
      const link = document.createElement('a')
      link.href = url
      link.download = `ai-council-${sessionId}.${exportExtensions[format]}`
      link.click()
      window.setTimeout(() => URL.revokeObjectURL(url), 1000)
      setStatus('idle')
    } catch {
      setStatus('error')
    }
  }

  return (
    <div className="export-actions">
      <label className="sr-only" htmlFor="export-format">Export format</label>
      <select id="export-format" className="button quiet" value={format}
        onChange={(event) => setFormat(event.target.value as ExportFormat)} disabled={status === 'downloading'}>
        <option value="markdown">Markdown</option>
        <option value="text">Plain text</option>
        <option value="json">JSON</option>
      </select>
      <button className="button" type="button" onClick={download} disabled={status === 'downloading'}>
        {status === 'downloading' ? 'Exporting…' : 'Export session'}
      </button>
      {status === 'error' && <span role="alert">Could not export this session. Try again.</span>}
    </div>
  )
}

function Prompt({ text, exportSessionId, answer }: { text: string; exportSessionId?: string; answer: boolean }) {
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
        <h3 id="prompt-title">{exportSessionId ? (answer ? 'Final answer' : 'Final prompt') : 'Saved synthesis'}</h3>
        <div className="export-actions">
          <button type="button" className="button quiet" onClick={copy}>{answer ? 'Copy answer' : 'Copy prompt'}</button>
          {exportSessionId && <SessionExport key={exportSessionId} sessionId={exportSessionId} />}
        </div>
      </header>
      {!exportSessionId && <p className="message">Final verification has yet to be saved.</p>}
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

function SessionView({ item, onChanged }: { item: SessionDetail; onChanged: () => void }) {
  const [view, setView] = useState<'summary' | 'requirements' | 'evidence'>(item.status === 'draft' ? 'requirements' : 'summary')
  const [requesting, setRequesting] = useState(false)
  const [actionError, setActionError] = useState('')
  const prompt = item.final ?? item.steps.find((step) => step.stage === 'synthesis')?.text
  const title = taskTitle(item.task)
  const paused = item.status === 'paused'
  const hasUnmatchedCloudAttempt = item.cloud_budget?.attempted_stages.some(
    (stage) => !item.steps.some((step) => step.stage === stage && step.provider === 'codex'),
  )

  async function requestAction(action: 'resume' | 'cancel') {
    setRequesting(true)
    setActionError('')
    try {
      const request: RequestInit = { method: 'POST' }
      if (action === 'resume') {
        request.headers = { 'Content-Type': 'application/json' }
        request.body = JSON.stringify({
          execution_revision: item.execution.execution_revision,
          state_revision: item.execution.state_revision,
        })
      }
      const response = await fetch(`/api/sessions/${item.id}/${action}`, request)
      if (response.status === 202) onChanged()
      else if (response.status === 409) {
        const conflict: { detail?: string } = await response.json()
        setActionError(conflict.detail ?? 'The session state changed. Refresh and retry.')
      } else setActionError(`Could not ${action} this session.`)
    } catch {
      setActionError('The request response was lost. Refresh to check the session status.')
    } finally {
      setRequesting(false)
    }
  }

  return (
    <>
      <header className="detail-heading">
        <div className="detail-meta"><span>{item.mode === 'hybrid' ? 'Hybrid run' : 'Local run'}</span><Status value={detailStatus(item)} /><span>{sessionDate(item.created_at)}</span></div>
        <h2>{title}</h2>
        <p className="model-line">{[item.local_model, item.codex_model].filter(Boolean).join(' + ')}</p>
        {item.cloud_budget && <p className="form-note">Codex attempts {item.cloud_budget.attempted_stages.length} / {item.cloud_budget.limit}</p>}
        {item.local_budget?.limit != null && <p className="form-note">Ollama calls charged {item.local_budget.charged} / {item.local_budget.limit}</p>}
        {title !== item.task.trim() && (
          <details className="task-details"><summary>Original task</summary><p className="plain-text">{item.task}</p></details>
        )}
      </header>
      <nav className="session-actions registry-navigation" aria-label="Session views">
        <button type="button" className={`button ${view === 'summary' ? '' : 'quiet'}`} aria-pressed={view === 'summary'}
          onClick={() => setView('summary')}>Overview</button>
        <button type="button" className={`button ${view === 'requirements' ? '' : 'quiet'}`} aria-pressed={view === 'requirements'}
          onClick={() => setView('requirements')}>Requirements</button>
        <button type="button" className={`button ${view === 'evidence' ? '' : 'quiet'}`} aria-pressed={view === 'evidence'}
          onClick={() => setView('evidence')}>Evidence</button>
      </nav>
      {view !== 'summary' ? <RegistryWorkspace id={item.id} view={view} onApproved={onChanged} /> : <>
      {isRunning(item) && !item.recovery_required && (item.live
        ? <LiveProgress id={item.id} stages={stages} pausing={item.status === 'pausing'} />
        : <p className="run-progress" role="status">Session in progress. Saved stages update automatically.</p>)}
      {item.recovery_required && <p className="coverage-note stale" role="alert">The previous worker stopped before its final status could be saved.</p>}
      {item.approval_expired && <p className="coverage-note stale">Codex approval expired.</p>}
      {(item.resumable || paused) && (
        <div className="session-actions recovery-actions">
          {item.resumable && <button className="button" type="button" disabled={requesting}
            onClick={() => void requestAction('resume')}>Resume session</button>}
          {paused && <button className="button quiet" type="button" disabled={requesting}
            onClick={() => void requestAction('cancel')}>Cancel session</button>}
        </div>
      )}
      {actionError && <p className="coverage-note stale" role="alert">{actionError}</p>}
      {!isRunning(item) && hasUnmatchedCloudAttempt && <p className="coverage-note stale">A Codex attempt has no saved result. Start a newly authorized session to continue.</p>}
      {item.local_budget_blocked && <p className="coverage-note stale">The remaining Ollama calls cannot finish this run. Start a new session to continue.</p>}
      {!item.local_budget_blocked && !item.resumable && item.mode === 'local' && item.stale_stages.length === 0 && (item.recovery_required || ['failed', 'interrupted', 'cancelled'].includes(item.status)) && (
        <p className="coverage-note stale">To continue from saved stages, run <code>python -m ai_council resume {item.id}</code> from PowerShell.</p>
      )}
      {item.stale_stages.length > 0 && <p className="coverage-note stale">Requirements changed after this run. Saved results reflect the earlier revision.</p>}
      {prompt && <Prompt text={prompt} exportSessionId={item.final !== null ? item.id : undefined}
        answer={item.template === 'problem_solving'} />}
      {item.final_verification && <CoverageReport report={item.final_verification} />}
      <section className="checkpoints" aria-labelledby="checkpoints-title">
        <h3 id="checkpoints-title">Saved stages <span>{item.steps.length}</span></h3>
        {item.steps.length === 0 && <p className="message">This session has no saved stages yet.</p>}
        <ol>
          {item.steps.map((step) => <SavedCheckpoint key={step.stage} step={step} stale={item.stale_stages.includes(step.stage)} />)}
        </ol>
      </section>
      </>}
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
  const managingAgents = route === 'agents'
  const managingModels = route === 'models'
  const managingContext = route === 'context'
  const workspacePage = creating || managingAgents || managingModels || managingContext
  const id = workspacePage ? undefined : (route ?? sessions[0]?.id)
  const detail = useHistoryRequest<SessionDetail>(id ? `/api/sessions/${id}` : null, reload, isRunning)
  const active = detail && 'data' in detail ? detail.data : undefined
  const filter = query.trim().toLocaleLowerCase()
  const matching = sessions.filter((row) => row.task.toLocaleLowerCase().includes(filter))

  function focusDetail() {
    document.getElementById('session-detail')?.focus()
  }

  function refreshSessions() {
    setReload((count) => count + 1)
  }

  function showStarted(session: string) {
    window.location.hash = `session/${session}`
    setQuery('')
    refreshSessions()
  }

  return (
    <div className="app-shell" data-theme={theme}>
      <header className="topbar">
        <div className="brand"><span className="brand-mark" aria-hidden="true" />AI Council</div>
        <div className="top-actions">
          <a className="button new-link" href="#context" aria-current={managingContext ? 'location' : undefined} onClick={focusDetail}>Project context</a>
          <a className="button new-link" href="#models" aria-current={managingModels ? 'location' : undefined} onClick={focusDetail}>Models</a>
          <a className="button new-link" href="#agents" aria-current={managingAgents ? 'location' : undefined} onClick={focusDetail}>Agents</a>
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
            <button type="button" className="button quiet" onClick={refreshSessions}>Refresh</button>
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
          {managingAgents && <AgentManager />}
          {managingModels && <ModelManager />}
          {managingContext && <ProjectContext />}
          {id && !detail && <p className="message" role="status">Loading session…</p>}
          {detail && 'error' in detail && <p className="message" role="alert">{detail.error}</p>}
          {detail && 'data' in detail && <SessionView key={detail.data.id} item={detail.data} onChanged={refreshSessions} />}
          {!workspacePage && !id && history && 'data' in history && (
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
