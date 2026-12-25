import { StrictMode, useEffect, useState } from 'react'
import { createRoot } from 'react-dom/client'
import type { Checkpoint, Coverage, SavedFinding, SavedRebuttal, Session, SessionDetail } from './history'
import {
  executablePresetNames, providerLabels, useHistoryRequest, useHistoryRoute, workflowOutputHeadings,
} from './history'
import { NewSession } from './NewSession'
import { WorkflowEditor } from './WorkflowEditor'
import { Benchmarking } from './Benchmarking'
import { Diagnostics } from './Diagnostics'
import { AgentManager } from './AgentManager'
import { ModelManager } from './ModelManager'
import { ProjectContext } from './ProjectContext'
import { LiveProgress } from './LiveProgress'
import { WorkflowActivity } from './WorkflowActivity'
import { FailedAgentReplacement } from './FailedAgentReplacement'
import { Dashboard } from './Dashboard'
import { RegistryWorkspace } from './Registry'
import { PipelineStepper } from './components/PipelineStepper'
import {
  AlertTriangleIcon, CheckIcon, CopyIcon, CouncilLogo, DownloadIcon,
  IconAgents, IconBenchmarks, IconCitation, IconCloudGate, IconContext,
  IconCoverage, IconDashboard, IconDiagnostics, IconEvidence, IconLocalLock,
  IconModels, IconMoon, IconSidebar, IconSun, IconWorkflows, IconWorkspace,
  PlusIcon, RefreshIcon, SearchIcon,
} from './components/icons'
import { useTheme } from './theme'
import './style.css'

const stages: Record<string, string> = {
  ollama_proposal: 'Local proposal',
  codex_proposal: 'Codex proposal',
  independent_proposals: 'Independent proposal',
  cross_examination: 'Cross-examination',
  rebuttal: 'Rebuttal',
  revision: 'Proposal revision',
  synthesis: 'Synthesis',
  final_verification: 'Final verification',
}
const providers: Record<string, string> = providerLabels
const dateFormat = new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'short' })
const duration = new Intl.NumberFormat(undefined, { maximumFractionDigits: 3 })
const isRunning = (item: SessionDetail) => item.status === 'running' || item.status === 'pausing'
const hasRunningSession = (sessions: Session[]) => sessions.some((item) => item.status === 'running' || item.status === 'pausing')
const detailStatus = (item: SessionDetail) => item.recovery_required ? 'recovery needed' : item.status

function stageLabel(stage: string, checkpoint?: Checkpoint) {
  if (stage.startsWith('cloud_proposal:')) {
    const provider = stage.slice('cloud_proposal:'.length)
    return `${providers[provider] ?? provider} proposal`
  }
  if (stage.startsWith('cloud_review:')) {
    const provider = stage.slice('cloud_review:'.length)
    return `${providers[provider] ?? provider} review`
  }
  const [node, rawRound, slot] = stage.split(':')
  const round = checkpoint?.round ?? Number(rawRound)
  const agent = checkpoint?.agent_slot ?? slot
  return (stages[checkpoint?.node ?? node] ?? stage)
    + (round ? ` · Round ${round}` : '')
    + (agent ? ` · ${agent.replaceAll('-', ' ')}` : '')
}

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

function renderMarkedText(text: string) {
  const parts = text.split(/(<mark>[\s\S]*?<\/mark>)/g)
  return parts.map((part, index) => {
    if (part.startsWith('<mark>') && part.endsWith('</mark>')) {
      return <mark className="finding-mark" key={index}>{part.slice(6, -7)}</mark>
    }
    return part
  })
}

function CoverageReport({ report }: { report: Coverage }) {
  return (
    <section className="sheet" aria-labelledby="coverage-title">
      <header className="section-heading">
        <div>
          <p className="eyebrow">Coverage Inspector</p>
          <h3 id="coverage-title" className="section-title-with-icon">
            <IconCoverage size={15} />
            <span>Final coverage</span>
          </h3>
        </div>
        <Status value={report.status} />
      </header>
      {report.unresolved_targets.length > 0 && (
        <p className="coverage-note" data-severity="err">
          <AlertTriangleIcon />
          <span>Open targets <strong>{report.unresolved_targets.join(', ')}</strong></span>
        </p>
      )}
      <ul className="assessment-list">
        {report.assessments.map((entry) => (
          <li key={entry.target_id} data-assessment-status={entry.status}>
            <header>
              <strong className={entry.kind === 'task' ? undefined : 'finding-id'}>
                {entry.kind === 'task' ? 'Original task' : entry.target_id}
              </strong>
              <Status value={entry.status} />
            </header>
            <p>{entry.reason}</p>
            {entry.quote && <blockquote>{entry.quote}</blockquote>}
          </li>
        ))}
      </ul>
    </section>
  )
}

const decisionLabels = { accept: 'Accepted', reject: 'Rejected', unresolved: 'Unresolved' }

function sourceLabel(source: string) {
  return source === 'task' ? 'Original task' : stageLabel(source)
}

function FindingsReport({ findings, rebuttals, onSelectRequirement }: {
  findings: SavedFinding[]; rebuttals: SavedRebuttal[]; onSelectRequirement: (id: string) => void
}) {
  if (!findings.length) return null

  const responsesByFinding = new Map<string, SavedRebuttal[]>()
  for (const rebuttal of rebuttals) {
    const responses = responsesByFinding.get(rebuttal.finding_id) ?? []
    responses.push(rebuttal)
    responsesByFinding.set(rebuttal.finding_id, responses)
  }

  return (
    <section className="sheet" aria-labelledby="findings-title">
      <header className="section-heading">
        <h3 id="findings-title" className="section-title-with-icon">
          <IconCitation size={15} />
          <span>Review findings</span>
        </h3>
        <span className="form-note mono-meta">{findings.length} {findings.length === 1 ? 'finding' : 'findings'}</span>
      </header>
      <ul className="assessment-list">
        {findings.map((finding) => {
          const responses = responsesByFinding.get(finding.id)
          return (
            <li key={finding.id} data-finding-severity={finding.severity}>
              <header>
                <strong>
                  <span className="finding-id">{finding.id}</span>
                  {' · '}
                  {finding.category.replaceAll('_', ' ')}
                </strong>
                <Status value={finding.severity} />
              </header>
              <p>{renderMarkedText(finding.summary)}</p>
              <p><strong>Recommendation</strong> {renderMarkedText(finding.recommendation)}</p>
              {(finding.round !== null || finding.requirement_ids.length > 0) && (
                <div className="session-actions">
                  {finding.round !== null && <span className="form-note mono-meta">Round {finding.round}</span>}
                  {finding.requirement_ids.map((id) => (
                    <button className="button quiet req-chip" type="button" key={id}
                      aria-label={`Open requirement ${id}`} onClick={() => onSelectRequirement(id)}>{id}</button>
                  ))}
                </div>
              )}
              <blockquote>{finding.quote}<footer>{sourceLabel(finding.source)}</footer></blockquote>
              {responses && (
                <ul className="finding-decisions" aria-label="Rebuttal decisions">
                  {responses.map((response) => {
                    const author = response.responded_by ?? response.proposal_author
                    const label = providers[author] ?? author.replaceAll('-', ' ')
                    return (
                      <li key={response.proposal_author}>
                        <p><strong>{decisionLabels[response.decision]}</strong>
                          {' · '}{response.responded_by === null ? `No response from ${label}` : label}
                        </p>
                        <p>{response.reason}</p>
                        {response.quote && (
                          <blockquote>{response.quote}<footer>{sourceLabel(response.source)}</footer></blockquote>
                        )}
                      </li>
                    )
                  })}
                </ul>
              )}
            </li>
          )
        })}
      </ul>
    </section>
  )
}

function ProvenanceStrip({ steps }: { steps: Checkpoint[] }) {
  if (!steps.length) return null
  return (
    <section className="sheet" aria-labelledby="provenance-title">
      <header className="section-heading">
        <h3 id="provenance-title">Deliberation provenance</h3>
        <span className="form-note mono-meta">{steps.length} {steps.length === 1 ? 'pass' : 'passes'}</span>
      </header>
      <div className="provenance-strip">
        {steps.map((step) => (
          <div className="provenance-card" key={step.stage}>
            <span className="provenance-stage" title={stageLabel(step.stage, step)}>{stageLabel(step.stage, step)}</span>
            <span className="provenance-model" title={step.model ?? undefined}>
              {step.model ?? (step.provider ? (providers[step.provider] ?? step.provider) : '—')}
            </span>
            <span className="provenance-meta">
              <span>{step.provider ? (providers[step.provider] ?? step.provider) : 'System'}</span>
              <span>{step.seconds !== null && step.provider !== 'system' ? `${duration.format(step.seconds)} s` : '—'}</span>
            </span>
          </div>
        ))}
      </div>
    </section>
  )
}

const exportExtensions = { markdown: 'md', text: 'txt', json: 'json' } as const
type ExportFormat = keyof typeof exportExtensions

function SessionExport({ sessionId, executionRevision }: { sessionId: string; executionRevision?: number }) {
  const [format, setFormat] = useState<ExportFormat>('markdown')
  const [status, setStatus] = useState<'idle' | 'downloading' | 'error'>('idle')

  async function download() {
    setStatus('downloading')
    try {
      const revisionQuery = executionRevision === undefined ? '' : `&execution_revision=${executionRevision}`
      const response = await fetch(`/api/sessions/${sessionId}/export?format=${format}${revisionQuery}`)
      if (!response.ok) throw new Error('Export failed')
      const url = URL.createObjectURL(await response.blob())
      const link = document.createElement('a')
      link.href = url
      const revisionSuffix = executionRevision && executionRevision > 1 ? `-execution-${executionRevision}` : ''
      link.download = `ai-council-${sessionId}${revisionSuffix}.${exportExtensions[format]}`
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
        <DownloadIcon />
        {status === 'downloading' ? 'Exporting…' : 'Export session'}
      </button>
      {status === 'error' && <span className="coverage-note" data-severity="err" role="alert">Could not export this session. Try again.</span>}
    </div>
  )
}

function Prompt({ text, exportSessionId, executionRevision, heading }: {
  text: string; exportSessionId?: string; executionRevision?: number; heading: string
}) {
  const [feedback, setFeedback] = useState('')

  async function copy() {
    try {
      await navigator.clipboard.writeText(text)
      setFeedback('Copied')
    } catch {
      setFeedback('Clipboard unavailable. Select the text to copy it.')
    }
  }

  const isAnswer = heading === 'Final answer'
  return (
    <section className="sheet prompt-sheet" aria-labelledby="prompt-title">
      <header className="section-heading">
        <h3 id="prompt-title">{exportSessionId ? heading : 'Saved synthesis'}</h3>
        <div className="export-actions">
          <button type="button" className="button quiet" onClick={copy}>
            {feedback === 'Copied' ? <CheckIcon /> : <CopyIcon />}
            {isAnswer ? 'Copy answer' : 'Copy prompt'}
          </button>
          {exportSessionId && <SessionExport sessionId={exportSessionId} executionRevision={executionRevision} />}
        </div>
      </header>
      {!exportSessionId && <p className="message">Final verification has yet to be saved.</p>}
      <pre className="plain-text">{text}</pre>
      <span className="copy-feedback" role="status">{feedback}</span>
    </section>
  )
}

function SavedCheckpoint({ step, stale, focused, onToggle }: {
  step: Checkpoint; stale: boolean; focused: boolean; onToggle?: (open: boolean) => void
}) {
  const skipReasons: Record<string, string> = {
    no_new_findings: 'The previous review found no new issues.',
    no_assigned_findings: 'There were no findings assigned to this author.',
    no_accepted_findings: 'There were no accepted findings to revise.',
    local_budget: 'Remaining calls were reserved for required stages.',
  }
  return (
    <li id={`stage-${step.stage}`}>
      <details open={focused || undefined} onToggle={(event) => onToggle?.(event.currentTarget.open)}>
        <summary>
          <span>{stageLabel(step.stage, step)}</span>
          <span className="step-meta">
            {step.provider && (providers[step.provider] ?? step.provider)}
            {step.seconds !== null && step.provider !== 'system' && ` • ${duration.format(step.seconds)} s`}
            {step.inherited_from_revision && ` • Reused from execution ${step.inherited_from_revision}`}
            {stale && ' • Older revision'}
          </span>
        </summary>
        <div className="checkpoint-body">
          {step.model && <p className="form-note mono-meta">{step.model}</p>}
          {step.skip_reason && <p className="message">{skipReasons[step.skip_reason]}</p>}
          <pre className="plain-text">{step.text}</pre>
          {step.usage && Object.keys(step.usage).length > 0 && (
            <dl className="usage">
              {Object.entries(step.usage).map(([name, value]) => (
                <div key={name}><dt>{name.replaceAll('_', ' ')}</dt><dd>{value.toLocaleString()}</dd></div>
              ))}
            </dl>
          )}
        </div>
      </details>
    </li>
  )
}

function StageRerunPreview({ item, onChanged }: { item: SessionDetail; onChanged: () => void }) {
  const { id, steps, execution } = item
  const [stage, setStage] = useState('')
  const [reload, setReload] = useState(0)
  const [open, setOpen] = useState(false)
  const [saving, setSaving] = useState(false)
  const [starting, setStarting] = useState(false)
  const [saveError, setSaveError] = useState('')
  const [draftRevision, setDraftRevision] = useState(0)
  const preview = useHistoryRequest<{
    retained: string[]; invalidated: string[]; execution_available: boolean; execution_blocker?: string
  }>(
    stage ? `/api/sessions/${id}/rerun-preview?stage=${encodeURIComponent(stage)}` : null, reload,
  )
  const draftRequest = useHistoryRequest<{
    id: number; stage: string; execution_revision: number; state_revision: number
  }[]>(
    open ? `/api/sessions/${id}/rerun-drafts` : null, draftRevision,
  )
  const drafts = draftRequest && 'data' in draftRequest ? draftRequest.data.filter((draft) =>
    draft.execution_revision === execution.execution_revision && draft.state_revision === execution.state_revision,
  ) : []
  const selectedDraft = drafts.find((draft) => draft.stage === stage)
  const busy = saving || starting
  const checkpoints = new Map(steps.map((step) => [step.stage, step]))

  async function saveDraft() {
    setSaving(true)
    setSaveError('')
    try {
      const response = await fetch(`/api/sessions/${id}/rerun-drafts`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ stage, state_revision: execution.state_revision, execution_revision: execution.execution_revision }),
      })
      if (!response.ok) {
        const data = await response.json() as { detail?: unknown }
        throw new Error(typeof data.detail === 'string' ? data.detail : 'Could not save the rerun draft.')
      }
      setDraftRevision((revision) => revision + 1)
    } catch (error) {
      setSaveError(error instanceof Error ? error.message : 'Could not save the rerun draft.')
    } finally {
      setSaving(false)
    }
  }

  async function startDraft(draftId: number) {
    setStarting(true)
    setSaveError('')
    try {
      const response = await fetch(`/api/sessions/${id}/rerun-drafts/${draftId}/start`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ state_revision: execution.state_revision, execution_revision: execution.execution_revision }),
      })
      if (!response.ok) {
        const data = await response.json() as { detail?: unknown }
        throw new Error(typeof data.detail === 'string' ? data.detail : 'Could not start the rerun.')
      }
      onChanged()
    } catch (error) {
      setSaveError(error instanceof Error ? error.message : 'Could not start the rerun.')
    } finally {
      setStarting(false)
    }
  }

  function showStages(keys: string[]) {
    return keys.length
      ? <ul>{keys.map((key) => <li key={key}>{stageLabel(key, checkpoints.get(key))}</li>)}</ul>
      : <p className="form-note">None</p>
  }

  return (
    <details className="sheet rerun-preview" onToggle={(event) => setOpen(event.currentTarget.open)}>
      <summary>Preview stage rerun</summary>
      <div className="run-form">
        <p className="message">Review which results will be regenerated or reused. A rerun uses the remaining Ollama calls in this session.</p>
        <label>Stage to rerun
          <select value={stage} disabled={busy} onChange={(event) => {
            setStage(event.currentTarget.value)
            setSaveError('')
          }}>
            <option value="">Select a saved stage</option>
            {steps.map((step) => <option key={step.stage} value={step.stage}>{stageLabel(step.stage, step)}</option>)}
          </select>
        </label>
        {stage && !preview && <p className="message" role="status">Loading stage dependencies…</p>}
        {preview && 'error' in preview && (
          <div className="form-message">
            <p role="alert">{preview.error}</p>
            <button className="button quiet" type="button" onClick={() => setReload((count) => count + 1)}>Retry preview</button>
          </div>
        )}
        {preview && 'data' in preview && <>
          <div className="form-fields rerun-results">
            <section aria-label="Results to regenerate">
              <h4>Results to regenerate</h4>
              {showStages(preview.data.invalidated)}
            </section>
            <section aria-label="Unaffected results">
              <h4>Unaffected results</h4>
              {showStages(preview.data.retained)}
            </section>
          </div>
          <div className="session-actions">
            {draftRequest && 'data' in draftRequest && !selectedDraft && (
              <button type="button" className="button quiet" disabled={busy} onClick={() => void saveDraft()}>
                {saving ? 'Saving draft…' : 'Save rerun draft'}
              </button>
            )}
            {selectedDraft && preview.data.execution_available && (
              <button type="button" className="button" disabled={busy} onClick={() => void startDraft(selectedDraft.id)}>
                {starting ? 'Starting rerun…' : 'Start rerun'}
              </button>
            )}
          </div>
          {preview.data.execution_blocker && <p className="message">{preview.data.execution_blocker}</p>}
        </>}
        {saveError && <p className="message" role="alert">{saveError}</p>}
        {draftRequest && 'error' in draftRequest && <p className="message" role="alert">Could not load rerun drafts.</p>}
        {drafts.length > 0 && (
          <section className="rerun-results" aria-label="Saved rerun drafts">
            <h4>Saved rerun drafts</h4>
            <ul>{drafts.map((draft) => (
              <li key={draft.id}>Draft {draft.id} · {stageLabel(draft.stage, checkpoints.get(draft.stage))}</li>
            ))}</ul>
          </section>
        )}
      </div>
    </details>
  )
}

function ExecutionComparison({ item }: { item: SessionDetail }) {
  const [open, setOpen] = useState(false)
  const [reload, setReload] = useState(0)
  const [revision, setRevision] = useState(1)
  const currentRevision = item.execution.execution_revision
  const archived = useHistoryRequest<SessionDetail>(
    open ? `/api/sessions/${item.id}?execution_revision=${revision}` : null, reload,
  )

  function revisionOutput(detail: SessionDetail, title: string) {
    const output = detail.final ?? detail.steps.find((step) => step.stage === 'synthesis')?.text
    return (
      <section aria-label={title}>
        <h4>{title}</h4>
        {detail.final_verification && <p className="form-note">
          Final coverage: {detail.final_verification.status === 'covered' ? 'Covered' : 'Unresolved'}
        </p>}
        {output ? <pre className="plain-text">{output}</pre> : <p className="message">No saved synthesis.</p>}
      </section>
    )
  }

  return (
    <details className="sheet rerun-preview" onToggle={(event) => setOpen(event.currentTarget.open)}>
      <summary>Compare execution outputs</summary>
      <div className="run-form">
        {currentRevision > 2 && <label>Earlier execution
          <select value={revision} onChange={(event) => setRevision(Number(event.currentTarget.value))}>
            <option value={1}>Original execution</option>
            {Array.from({ length: currentRevision - 2 }, (_, index) => index + 2).map((value) =>
              <option key={value} value={value}>Execution revision {value}</option>,
            )}
          </select>
        </label>}
        {open && !archived && <p className="message" role="status">Loading earlier output…</p>}
        {archived && 'error' in archived && <div className="form-message">
          <p role="alert">{archived.error}</p>
          <button type="button" className="button quiet" onClick={() => setReload((count) => count + 1)}>Retry comparison</button>
        </div>}
        {archived && 'data' in archived && <div className="form-fields rerun-results">
          {revisionOutput(archived.data, revision === 1 ? 'Original execution' : `Execution revision ${revision}`)}
          {revisionOutput(item, `Execution revision ${currentRevision}`)}
          {revision > 1 && archived.data.final !== null && <a className="button quiet"
            href={`/api/sessions/${item.id}/export?execution_revision=${revision}`}>Download revision {revision}</a>}
        </div>}
      </div>
    </details>
  )
}

function SessionView({ item, onChanged }: { item: SessionDetail; onChanged: () => void }) {
  const [view, setView] = useState<'summary' | 'deliberation' | 'requirements' | 'evidence'>(
    item.status === 'draft' ? 'requirements' : 'summary',
  )
  const [focusedRequirement, setFocusedRequirement] = useState<string>()
  const [focusedStage, setFocusedStage] = useState<string>()
  const [requesting, setRequesting] = useState(false)
  const [actionError, setActionError] = useState('')
  const prompt = item.final ?? item.steps.find((step) => step.stage === 'synthesis')?.text
  const title = taskTitle(item.task)
  const paused = item.status === 'paused'
  const hasUnmatchedCloudAttempt = item.cloud_budget?.attempted_stages.some(
    (stage) => !item.steps.some((step) => step.stage === stage && step.provider === 'codex'),
  )

  function showView(next: typeof view) {
    setFocusedRequirement(undefined)
    setView(next)
  }

  function focusStage(stage: string) {
    setFocusedStage(stage)
    if (view === 'requirements' || view === 'evidence') setView('summary')
    window.requestAnimationFrame(() => {
      document.getElementById(`stage-${stage}`)?.scrollIntoView({ behavior: 'smooth', block: 'nearest' })
    })
  }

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
      const revision = action === 'cancel' ? `?execution_revision=${item.execution.execution_revision}` : ''
      const response = await fetch(`/api/sessions/${item.id}/${action}${revision}`, request)
      if (response.status === 202) onChanged()
      else if (response.status === 409 || response.status === 422) {
        const conflict: { detail?: string } = await response.json()
        setActionError(conflict.detail ?? 'The session state changed. Refresh and retry.')
      } else setActionError(`Could not ${action} this session.`)
    } catch {
      setActionError('The request response was lost. Refresh to check the session status.')
    } finally {
      setRequesting(false)
    }
  }

  const modeLabel = item.preset
    ? `${executablePresetNames[item.preset]} preset`
    : item.mode === 'hybrid' ? 'Hybrid run' : 'Local run'

  const checkpointsSection = (
    <section className="checkpoints" aria-labelledby="checkpoints-title">
      <header className="section-heading">
        <h3 id="checkpoints-title">Saved stages</h3>
        <span className="form-note mono-meta">{item.steps.length}</span>
      </header>
      {item.steps.length === 0 && <p className="message">This session has no saved stages yet.</p>}
      <ol>
        {item.steps.map((step) => (
          <SavedCheckpoint
            key={step.stage}
            step={step}
            stale={item.stale_stages.includes(step.stage)}
            focused={focusedStage === step.stage}
            onToggle={(open) => {
              if (!open && focusedStage === step.stage) setFocusedStage(undefined)
            }}
          />
        ))}
      </ol>
    </section>
  )

  return (
    <>
      <header className="detail-heading">
        <div className="detail-meta">
          <Status value={detailStatus(item)} />
          <span className="meta-sep" aria-hidden="true">·</span>
          <span>{modeLabel}</span>
          <span className="meta-sep" aria-hidden="true">·</span>
          <span>{sessionDate(item.created_at)}</span>
          {item.agent_catalog_revision ? (
            <>
              <span className="meta-sep" aria-hidden="true">·</span>
              <span>Agent catalog r{item.agent_catalog_revision}</span>
            </>
          ) : null}
          {item.preset && item.execution.context != null && (
            <>
              <span className="meta-sep" aria-hidden="true">·</span>
              <span>Context {item.execution.context.toLocaleString()} tokens</span>
            </>
          )}
          {item.execution_elapsed_seconds != null && (
            <>
              <span className="meta-sep" aria-hidden="true">·</span>
              <span>Elapsed wall time {Math.floor(item.execution_elapsed_seconds / 60)}m {item.execution_elapsed_seconds % 60}s</span>
            </>
          )}
          <span className="meta-sep" aria-hidden="true">·</span>
          <span className="mono-meta" title={item.id}>{item.id.slice(0, 12)}</span>
        </div>
        <h2>{title}</h2>
        <p className="model-line">{item.preset ? [...new Set(item.steps.flatMap((step) => step.model ? [step.model] : []))].join(' + ')
          : item.council_config ? [
            `Main brain: ${providers[item.council_config.main_brain.provider] ?? item.council_config.main_brain.provider} (${item.council_config.main_brain.model ?? item.local_model})`,
            ...item.council_config.council_members.map(
              (member) => `${providers[member.provider] ?? member.provider} (${member.model ?? 'default'}, ${member.role})`,
            ),
            item.local_model ? `Local: ${item.local_model}` : null,
          ].filter(Boolean).join(' · ')
          : [item.local_model, item.codex_model].filter(Boolean).join(' + ')}</p>
        {(item.cloud_budget || item.local_budget?.limit != null) && (
          <div className="budget-line">
            {item.cloud_budget && (
              <span>{item.council_config ? 'Cloud attempts' : 'Codex attempts'} {item.cloud_budget.attempted_stages.length} / {item.cloud_budget.limit}</span>
            )}
            {item.local_budget?.limit != null && (
              <span>Ollama calls charged {item.local_budget.charged} / {item.local_budget.limit}</span>
            )}
          </div>
        )}
        {title !== item.task.trim() && (
          <details className="task-details"><summary>Original task</summary><p>{item.task}</p></details>
        )}
      </header>
      <nav className="session-tabs" aria-label="Session views">
        <button type="button" className="session-tab" aria-pressed={view === 'summary'}
          onClick={() => showView('summary')}>Overview</button>
        <button type="button" className="session-tab" aria-pressed={view === 'deliberation'}
          onClick={() => showView('deliberation')}>Deliberation</button>
        <button type="button" className="session-tab" aria-pressed={view === 'requirements'}
          onClick={() => showView('requirements')}>Requirements</button>
        <button type="button" className="session-tab" aria-pressed={view === 'evidence'}
          onClick={() => showView('evidence')}>
          <IconEvidence size={14} />
          <span>Evidence</span>
        </button>
      </nav>
      {view === 'requirements' || view === 'evidence' ? (
        <RegistryWorkspace id={item.id} view={view} onApproved={onChanged} focusedRequirement={focusedRequirement} />
      ) : view === 'deliberation' ? (
        <div className="session-main-col">
          <PipelineStepper steps={item.steps} status={item.status}
            finalVerification={item.final_verification} onSelectStage={focusStage} />
          <ProvenanceStrip steps={item.steps} />
          <FindingsReport findings={item.findings} rebuttals={item.rebuttals} onSelectRequirement={(id) => {
            setFocusedRequirement(id)
            setView('requirements')
          }} />
          {item.rejected_findings.length > 0 && (
            <section className="sheet" aria-labelledby="rejected-findings-title">
              <header className="section-heading">
                <h3 id="rejected-findings-title">Review claims without a matching quote</h3>
              </header>
              <ul className="assessment-list">
                {item.rejected_findings.map((finding, index) => (
                  <li key={index}><p>{finding.summary}</p><p className="form-note">Round {finding.round} · {finding.reason}</p></li>
                ))}
              </ul>
            </section>
          )}
          {checkpointsSection}
          {item.preset === 'local_only' && item.status === 'complete' &&
            <StageRerunPreview key={item.execution.execution_revision} item={item} onChanged={onChanged} />}
          {item.preset === 'local_only' && item.status === 'failed' && item.execution.execution_revision === 1 &&
            <FailedAgentReplacement id={item.id} stageLabel={stageLabel} onChanged={onChanged} />}
          {item.status !== 'draft' && <WorkflowActivity id={item.id} stageLabel={stageLabel} status={item.status} />}
        </div>
      ) : (
        <div className="session-workbench" data-inspector={item.final_verification ? 'open' : 'none'}>
          <div className="session-main-col">
            <PipelineStepper steps={item.steps} status={item.status}
              finalVerification={item.final_verification} onSelectStage={focusStage} />
            {isRunning(item) && !item.recovery_required && (item.live
              ? <LiveProgress key={item.execution.execution_revision} id={item.id}
                executionRevision={item.execution.execution_revision} stageLabel={stageLabel} pausing={item.status === 'pausing'} />
              : <p className="run-progress" role="status">Session in progress. Saved stages update automatically.</p>)}
            {item.recovery_required && (
              <p className="coverage-note stale" data-severity="err" role="alert">
                The previous worker stopped before its final status could be saved.
              </p>
            )}
            {item.approval_expired && <p className="coverage-note stale">Codex approval expired.</p>}
            {item.preset_expired && <p className="coverage-note stale">The preset session time limit expired. Start a new session.</p>}
            {item.converged_at_round !== null && <p className="message">Review round {item.converged_at_round} found no new issues.</p>}
            {(item.resumable || paused) && (
              <div className="session-actions recovery-actions">
                {item.resumable && <button className="button" type="button" disabled={requesting}
                  onClick={() => void requestAction('resume')}>Resume session</button>}
                {paused && <button className="button quiet" type="button" disabled={requesting}
                  onClick={() => void requestAction('cancel')}>Cancel session</button>}
              </div>
            )}
            {actionError && <p className="coverage-note stale" data-severity="err" role="alert">{actionError}</p>}
            {!isRunning(item) && hasUnmatchedCloudAttempt && (
              <p className="coverage-note stale">A Codex attempt has no saved result. Start a newly authorized session to continue.</p>
            )}
            {item.local_budget_blocked && (
              <p className="coverage-note stale">The remaining Ollama calls cannot finish this run. Start a new session to continue.</p>
            )}
            {!item.preset && !item.local_budget_blocked && !item.resumable && item.mode === 'local' && item.stale_stages.length === 0 && (item.recovery_required || ['failed', 'interrupted', 'cancelled'].includes(item.status)) && (
              <p className="coverage-note stale">To continue from saved stages, run <code>python -m ai_council resume {item.id}</code> from PowerShell.</p>
            )}
            {item.stale_stages.length > 0 && (
              <p className="coverage-note stale">Requirements changed after this run. Saved results reflect the earlier revision.</p>
            )}
            {item.execution.execution_revision > 1 && (
              <div className="revision-banner">
                <span><strong>Execution revision {item.execution.execution_revision}</strong></span>
                <div className="session-actions">
                  {!item.replacement && (
                    <a className="button quiet" href={`/api/sessions/${item.id}/export?execution_revision=1`}>Download original execution</a>
                  )}
                  {item.replacement && (
                    <span className="form-note">
                      Replacement model {item.replacement.model} · {stageLabel(item.replacement.stage)}
                    </span>
                  )}
                </div>
              </div>
            )}
            {prompt && <Prompt text={prompt} exportSessionId={item.final !== null ? item.id : undefined}
              executionRevision={item.preset ? item.execution.execution_revision : undefined}
              heading={workflowOutputHeadings[item.template] ?? 'Final prompt'} />}
            <ProvenanceStrip steps={item.steps} />
            {item.final !== null && item.execution.execution_revision > 1 &&
              <ExecutionComparison key={item.execution.execution_revision} item={item} />}
            <FindingsReport findings={item.findings} rebuttals={item.rebuttals} onSelectRequirement={(id) => {
              setFocusedRequirement(id)
              setView('requirements')
            }} />
            {item.rejected_findings.length > 0 && (
              <section className="sheet" aria-labelledby="rejected-findings-title">
                <header className="section-heading">
                  <h3 id="rejected-findings-title">Review claims without a matching quote</h3>
                </header>
                <ul className="assessment-list">
                  {item.rejected_findings.map((finding, index) => (
                    <li key={index}><p>{finding.summary}</p><p className="form-note">Round {finding.round} · {finding.reason}</p></li>
                  ))}
                </ul>
              </section>
            )}
            {checkpointsSection}
            {item.preset === 'local_only' && item.status === 'complete' &&
              <StageRerunPreview key={item.execution.execution_revision} item={item} onChanged={onChanged} />}
            {item.preset === 'local_only' && item.status === 'failed' && item.execution.execution_revision === 1 &&
              <FailedAgentReplacement id={item.id} stageLabel={stageLabel} onChanged={onChanged} />}
            {item.status !== 'draft' && <WorkflowActivity id={item.id} stageLabel={stageLabel} status={item.status} />}
          </div>
          {item.final_verification && (
            <aside className="coverage-inspector" aria-label="Coverage Inspector">
              <CoverageReport report={item.final_verification} />
            </aside>
          )}
        </div>
      )}
    </>
  )
}

function App() {
  const [query, setQuery] = useState('')
  const [reload, setReload] = useState(0)
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false)
  const { theme, toggleTheme } = useTheme()
  const route = useHistoryRoute()
  const dashboarding = route === 'dashboard'
  const history = useHistoryRequest<Session[]>('/api/sessions', reload, dashboarding ? hasRunningSession : undefined)
  const sessions = history && 'data' in history ? history.data : []
  const creating = route === 'new'
  const editingWorkflows = route === 'workflows'
  const benchmarking = route === 'benchmarks'
  const diagnosing = route === 'diagnostics'
  const managingAgents = route === 'agents'
  const managingModels = route === 'models'
  const managingContext = route === 'context'
  const workspacePage = (
    dashboarding || creating || editingWorkflows || benchmarking || diagnosing
    || managingAgents || managingModels || managingContext
  )
  const id = workspacePage ? undefined : (route ?? sessions[0]?.id)
  const detail = useHistoryRequest<SessionDetail>(id ? `/api/sessions/${id}` : null, reload, isRunning)
  const active = detail && 'data' in detail ? detail.data : undefined
  const filter = query.trim().toLocaleLowerCase()
  const matching = sessions.filter((row) => row.task.toLocaleLowerCase().includes(filter))
  const isHybridPosture = Boolean(
    active && (active.mode === 'hybrid' || active.council_config || (active.cloud_budget && active.cloud_budget.limit > 0)),
  )

  function focusDetail() {
    document.getElementById('session-detail')?.focus()
  }

  useEffect(() => {
    window.scrollTo(0, 0)
  }, [route])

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
        <div className="topbar-left">
          <button
            type="button"
            className="sidebar-toggle"
            aria-label={sidebarCollapsed ? 'Expand session index' : 'Collapse session index'}
            aria-expanded={!sidebarCollapsed}
            onClick={() => setSidebarCollapsed((value) => !value)}
          >
            <IconSidebar size={16} />
          </button>
          <a className="brand" href="#dashboard" onClick={focusDetail}>
            <CouncilLogo size={24} />
            <span>AI Council</span>
          </a>
        </div>
        <div className="topbar-nav" role="group" aria-label="Primary navigation">
          <a className="topbar-nav-link" href={sessions[0] ? `#session/${sessions[0].id}` : '#'}
            aria-current={!workspacePage ? 'location' : undefined} onClick={focusDetail}>
            <IconWorkspace size={14} className="nav-icon" />
            <span>Workspace</span>
          </a>
          <a className="topbar-nav-link" href="#dashboard"
            aria-current={dashboarding ? 'location' : undefined} onClick={focusDetail}>
            <IconDashboard size={14} className="nav-icon" />
            <span>Dashboard</span>
          </a>
          <a className="topbar-nav-link" href="#context"
            aria-current={managingContext ? 'location' : undefined} onClick={focusDetail}>
            <IconContext size={14} className="nav-icon" />
            <span>Context</span>
          </a>
          <a className="topbar-nav-link" href="#models"
            aria-current={managingModels ? 'location' : undefined} onClick={focusDetail}>
            <IconModels size={14} className="nav-icon" />
            <span>Models</span>
          </a>
          <a className="topbar-nav-link" href="#agents"
            aria-current={managingAgents ? 'location' : undefined} onClick={focusDetail}>
            <IconAgents size={14} className="nav-icon" />
            <span>Agents</span>
          </a>
          <a className="topbar-nav-link" href="#workflows"
            aria-current={editingWorkflows ? 'location' : undefined} onClick={focusDetail}>
            <IconWorkflows size={14} className="nav-icon" />
            <span>Workflows</span>
          </a>
          <a className="topbar-nav-link" href="#benchmarks"
            aria-current={benchmarking ? 'location' : undefined} onClick={focusDetail}>
            <IconBenchmarks size={14} className="nav-icon" />
            <span>Benchmarks</span>
          </a>
          <a className="topbar-nav-link" href="#diagnostics"
            aria-current={diagnosing ? 'location' : undefined} onClick={focusDetail}>
            <IconDiagnostics size={14} className="nav-icon" />
            <span>Diagnostics</span>
          </a>
        </div>
        <div className="topbar-controls">
          <span className="posture-badge" data-posture={isHybridPosture ? 'hybrid' : 'local'}>
            {isHybridPosture ? <IconCloudGate size={13} /> : <IconLocalLock size={13} />}
            <span>{isHybridPosture ? 'Hybrid · Cloud' : 'Local-Only · Ollama'}</span>
          </span>
          <button
            type="button"
            className="theme-toggle"
            aria-label={theme === 'dark' ? 'Switch to light mode' : 'Switch to dark mode'}
            aria-pressed={theme === 'dark'}
            onClick={toggleTheme}
          >
            {theme === 'dark' ? <IconSun size={15} /> : <IconMoon size={15} />}
            <span className="theme-toggle-text">{theme === 'dark' ? 'Light' : 'Dark'}</span>
          </button>
          <a className="button new-link" href="#new" aria-current={creating ? 'location' : undefined} onClick={focusDetail}>
            <PlusIcon />
            <span>New session</span>
          </a>
        </div>
      </header>
      <div className="workspace" data-sidebar={sidebarCollapsed ? 'collapsed' : 'open'}>
        <aside className="history" aria-labelledby="history-title">
          <div className="history-heading">
            <h1 id="history-title">Session Index</h1>
            <button type="button" className="button quiet history-refresh" onClick={refreshSessions}>
              <RefreshIcon />
              <span>Refresh</span>
            </button>
          </div>
          <label className="sr-only" htmlFor="search">Search recent sessions</label>
          <div className="search-wrap">
            <SearchIcon className="search-icon" />
            <input id="search" className="search" type="search" value={query}
              onChange={(event) => setQuery(event.target.value)} placeholder="Filter sessions…" />
          </div>
          {!history && <p className="message" role="status">Loading sessions…</p>}
          {history && 'error' in history && <p className="message" role="alert">{history.error} Try refreshing.</p>}
          {history && 'data' in history && (
            <nav aria-label="Recent sessions">
              <p className="list-count">{filter ? `${matching.length} of ${sessions.length} recent sessions` : `${sessions.length} recent sessions`}</p>
              <ul>
                {matching.map((row) => (
                  <li key={row.id}>
                    <a className="session-link" href={`#session/${row.id}`} aria-current={row.id === id ? 'location' : undefined} onClick={focusDetail}>
                      <span className="session-link-top">
                        <span className="session-id-mono">{row.id.slice(0, 8)}</span>
                        <Status value={active?.id === row.id ? detailStatus(active) : row.status} />
                      </span>
                      <strong>{taskTitle(row.task)}</strong>
                      <span className="session-meta">
                        <span>{row.preset ? `${executablePresetNames[row.preset]} preset` : row.mode === 'hybrid' ? 'Hybrid' : 'Local'}</span>
                        <span className="saved-at">{sessionDate(row.created_at)}</span>
                      </span>
                    </a>
                  </li>
                ))}
              </ul>
              {filter && matching.length === 0 && <p className="message">No matching sessions.</p>}
            </nav>
          )}
        </aside>
        <main className="detail" id="session-detail" tabIndex={-1} aria-label={
          dashboarding ? 'Dashboard'
            : benchmarking ? 'Benchmarking'
              : diagnosing ? 'Diagnostics'
                : 'Session detail'
        }>
          {dashboarding && <Dashboard sessions={history && 'data' in history ? history.data : undefined}
            error={history && 'error' in history ? history.error : undefined} onRefresh={refreshSessions}
            onSelect={focusDetail} formatTitle={taskTitle} formatDate={sessionDate} />}
          {creating && <NewSession onStarted={showStarted} />}
          {editingWorkflows && <WorkflowEditor onStarted={showStarted} />}
          {benchmarking && <Benchmarking />}
          {diagnosing && <Diagnostics />}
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
