import { useEffect, useRef, useState } from 'react'
import type { FormEvent } from 'react'
import { useHistoryRequest } from './history'
import { WorkflowTemplateSelect } from './NewSession'
import { ContextPicker } from './ProjectContext'
import './Registry.css'

type Conflict = { requirement_id: string; status: 'open' | 'resolved'; note: string; resolution?: string }
type Requirement = {
  id: string; original_text: string; interpretation: string; priority: string; acceptance_criterion: string
  verification_status: string; conflicts: Conflict[]
}
type Registry = {
  status: string; revision: number | null; current_revision: number | null; pinned_revision: number | null
  entries: Requirement[]; revisions: { revision: number; created_at: string }[]
  assumptions: { id: string; summary: string; requirement_ids: string[] }[]
}
type Evidence = {
  id: string; requirement_id: string; path: string; start_line: number; end_line: number
  source_status: string; kind: string; label: string | null; locator: string | null
}
type EvidenceReport = {
  requirements: { id: string; recorded_status: string; verification_status: string; note: string | null }[]
  evidence: Evidence[]
  claims: { id: string; requirement_id: string; text: string; classification: string; effective_classification: string; evidence_refs: string[] }[]
  verification_history: { requirement_id: string; status: string; note: string; created_at: string; evidence_refs: string[] }[]
}

const priorities = ['required', 'preferred', 'optional']
const statuses = ['pending', 'covered', 'verified', 'partial', 'failed', 'unresolved', 'not_applicable']
const classes = ['verified', 'supported_inference', 'assumption', 'unverified', 'contradicted']
const evidenceKinds = { file: 'Project file', test: 'Saved test result', command: 'Saved command result', document: 'Supplied document', external: 'Saved external source' }
type EvidenceKind = keyof typeof evidenceKinds
const readable = (status: string) => status.replaceAll('_', ' ')

function text(data: FormData, field: string) {
  return String(data.get(field) ?? '').trim()
}

function Options({ values }: { values: string[] }) {
  return <>{values.map((value) => <option value={value} key={value}>{readable(value)}</option>)}</>
}

function RegistryForm({ action, submit, onSaved, children }: {
  action: string
  submit: (data: FormData) => Record<string, unknown> | undefined
  onSaved: () => void
  children: React.ReactNode
}) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (busy) return
    const body = submit(new FormData(event.currentTarget))
    if (!body) {
      setError('Make a change before saving.')
      return
    }
    setBusy(true)
    setError('')
    try {
      const response = await fetch(action, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
      })
      if (response.ok) onSaved()
      else {
        const result: { detail?: unknown } = await response.json()
        setError(typeof result.detail === 'string' ? result.detail : 'Could not save this change.')
      }
    } catch {
      setError('The response was lost. Refresh to check whether the change was saved.')
    } finally {
      setBusy(false)
    }
  }

  return (
    <form className="registry-form" onSubmit={(event) => void save(event)}>
      <fieldset disabled={busy}>
        {children}
        {error && <p className="coverage-note stale" role="alert">{error}</p>}
      </fieldset>
    </form>
  )
}

function RequirementList({ registry, revision, endpoint, onSaved, onApproved, focusedRequirement }: {
  registry: Registry; revision: number; endpoint: string; onSaved: () => void; onApproved: () => void
  focusedRequirement?: string
}) {
  const focusedDetails = useRef<HTMLDetailsElement>(null)
  const action = `${endpoint}/requirements/revise`
  const editable = revision === registry.current_revision
  const conflictsOpen = registry.entries.some((entry) => entry.conflicts.some((conflict) => conflict.status === 'open'))

  useEffect(() => {
    const details = focusedDetails.current
    if (!focusedRequirement || !details) return
    details.open = true
    details.querySelector('summary')?.focus()
  }, [focusedRequirement])

  return (
    <>
      {registry.entries.map((entry) => (
        <details className="registry-item" key={entry.id} ref={entry.id === focusedRequirement ? focusedDetails : undefined}>
          <summary><strong>{entry.id}</strong> {entry.interpretation} <span className="form-note">{entry.verification_status === 'not_applicable' ? 'Excluded' : readable(entry.priority)}</span></summary>
          <div className="registry-item-body">
            <p className="form-note">Original requirement</p>
            <p className="plain-text">{entry.original_text}</p>
            {editable ? (
              <RegistryForm action={action} onSaved={onSaved} submit={(data) => {
                const changes: Record<string, string> = {}
                const interpretation = text(data, 'interpretation')
                const acceptance = text(data, 'acceptance_criterion')
                const priority = text(data, 'priority')
                const status = text(data, 'status')
                if (interpretation !== entry.interpretation) changes.interpretation = interpretation
                if (acceptance && acceptance !== entry.acceptance_criterion) changes.acceptance_criterion = acceptance
                if (priority !== entry.priority) changes.priority = priority
                if (status !== entry.verification_status) changes.status = status
                return Object.keys(changes).length ? { revision, requirement_id: entry.id, ...changes } : undefined
              }}>
                <label>Interpretation<textarea name="interpretation" rows={2} defaultValue={entry.interpretation} required maxLength={500} /></label>
                <label>Acceptance criterion<input name="acceptance_criterion" defaultValue={entry.acceptance_criterion} maxLength={500} /></label>
                <div className="form-fields">
                  <label>Priority<select name="priority" defaultValue={entry.priority}><Options values={priorities} /></select></label>
                  <label>Scope<select name="status" defaultValue={entry.verification_status}>
                    <option value="pending">In scope</option><option value="not_applicable">Excluded</option>
                  </select></label>
                </div>
                <button className="button" type="submit">Save requirement</button>
              </RegistryForm>
            ) : entry.acceptance_criterion && <p>Acceptance criterion · {entry.acceptance_criterion}</p>}
            {entry.conflicts.length > 0 && <ul className="registry-list" aria-label={`${entry.id} conflicts`}>
              {entry.conflicts.map((conflict) => <li key={conflict.requirement_id}>
                <strong>{conflict.requirement_id} · {readable(conflict.status)}</strong>
                <p>{conflict.note}</p>
                {conflict.resolution && <p>{conflict.resolution}</p>}
                {editable && conflict.status === 'open' && <RegistryForm action={action} onSaved={onSaved} submit={(data) => ({
                  revision, requirement_id: entry.id, conflict_with: conflict.requirement_id,
                  conflict_action: 'resolve', conflict_note: text(data, 'note'),
                })}>
                  <label>Resolution<input name="note" required maxLength={500} /></label>
                  <button className="button quiet" type="submit">Resolve conflict</button>
                </RegistryForm>}
              </li>)}
            </ul>}
            {editable && registry.entries.some((other) => other.id !== entry.id && !entry.conflicts.some(
              (conflict) => conflict.requirement_id === other.id && conflict.status === 'open',
            )) && (
              <details>
                <summary>Record a conflict</summary>
                <RegistryForm action={action} onSaved={onSaved} submit={(data) => ({
                  revision, requirement_id: entry.id, conflict_with: text(data, 'other'),
                  conflict_action: 'add', conflict_note: text(data, 'note'),
                })}>
                  <label>Conflicting requirement<select name="other" required>
                    {registry.entries.filter((other) => other.id !== entry.id && !entry.conflicts.some(
                      (conflict) => conflict.requirement_id === other.id && conflict.status === 'open',
                    )).map((other) => <option key={other.id} value={other.id}>{other.id} · {other.interpretation}</option>)}
                  </select></label>
                  <label>Conflict description<input name="note" required maxLength={500} /></label>
                  <button className="button quiet" type="submit">Save conflict</button>
                </RegistryForm>
              </details>
            )}
          </div>
        </details>
      ))}
      {editable && (
        <details className="registry-item">
          <summary>Add a requirement</summary>
          <div className="registry-item-body">
            <RegistryForm action={action} onSaved={onSaved} submit={(data) => ({ revision, addition: text(data, 'addition') })}>
              <label>Requirement<textarea name="addition" required maxLength={500} rows={2} /></label>
              <button className="button" type="submit">Add requirement</button>
            </RegistryForm>
          </div>
        </details>
      )}
      {editable && registry.status === 'draft' && (
        <div className="registry-item-body">
          {conflictsOpen && <p className="coverage-note">Resolve open requirement conflicts before starting.</p>}
          <RegistryForm action={`${endpoint}/requirements/approve`} onSaved={onApproved} submit={(data) => ({
            revision, template: text(data, 'template'), mode: text(data, 'mode'), context: Number(data.get('context')),
            ...(data.get('context_snapshot_id') ? { context_snapshot_id: Number(data.get('context_snapshot_id')) } : {}),
          })}>
            <WorkflowTemplateSelect />
            <div className="form-fields">
              <label>Execution mode<select name="mode"><option value="local">Local only</option><option value="hybrid">Hybrid with Codex</option></select></label>
              <label>Context<select name="context"><option value="8192">8,192 tokens</option><option value="16384">16,384 tokens</option></select></label>
            </div>
            <ContextPicker />
            <p className="form-note">For hybrid runs, review and approve each Codex payload separately.</p>
            <button type="submit" className="button" disabled={conflictsOpen}>Approve revision {revision} and start</button>
          </RegistryForm>
        </div>
      )}
    </>
  )
}

const comparisonFields = [
  ['original_text', 'Original requirement'],
  ['interpretation', 'Interpretation'],
  ['acceptance_criterion', 'Acceptance criterion'],
  ['priority', 'Priority'],
  ['verification_status', 'Status'],
  ['conflicts', 'Conflicts'],
] as const

function comparisonValue(entry: Requirement | undefined, field: typeof comparisonFields[number][0]) {
  if (!entry) return ''
  if (field === 'conflicts') {
    return [...entry.conflicts].sort((a, b) => a.requirement_id.localeCompare(b.requirement_id))
      .map((conflict) => [
        `${conflict.requirement_id} · ${readable(conflict.status)}`, conflict.note, conflict.resolution,
      ].filter(Boolean).join('\n')).join('\n\n')
  }
  return field === 'verification_status' ? readable(entry[field]) : entry[field]
}

function RevisionComparison({ url, reload, after }: { url: string; reload: number; after: Registry }) {
  const result = useHistoryRequest<Registry>(url, reload)
  if (!result) return <p className="registry-item-body form-note" role="status">Loading comparison…</p>
  if ('error' in result) return <p className="registry-item-body" role="alert">{result.error}</p>

  const before = result.data
  const previous = new Map(before.entries.map((entry) => [entry.id, entry]))
  const current = new Map(after.entries.map((entry) => [entry.id, entry]))
  const ids = new Set([...previous.keys(), ...current.keys()])
  const changes = []
  for (const id of ids) {
    const oldEntry = previous.get(id)
    const newEntry = current.get(id)
    const fields = comparisonFields.flatMap(([field, label]) => {
      const oldValue = comparisonValue(oldEntry, field)
      const newValue = comparisonValue(newEntry, field)
      return oldValue === newValue ? [] : [{ label, oldValue, newValue }]
    })
    if (fields.length) {
      changes.push({ id, fields, change: !oldEntry ? 'Added' : !newEntry ? 'Removed' : 'Changed' })
    }
  }

  return (
    <section className="registry-item-body" aria-labelledby="revision-comparison-title">
      <h4 id="revision-comparison-title">Revision comparison</h4>
      <p className="form-note">Revision {before.revision} compared with selected revision {after.revision}.</p>
      {changes.length === 0 && <p>No differences between these revisions.</p>}
      {changes.map(({ id, fields, change }) => (
        <table className="registry-comparison" key={id}>
          <caption>{id} · {change}</caption>
          <thead>
            <tr>
              <th scope="col">Field</th>
              <th scope="col">Revision {before.revision}</th>
              <th scope="col">Revision {after.revision} (selected)</th>
            </tr>
          </thead>
          <tbody>
            {fields.map(({ label, oldValue, newValue }) => (
              <tr key={label}>
                <th scope="row">{label}</th>
                <td>{oldValue || '—'}</td>
                <td>{newValue || '—'}</td>
              </tr>
            ))}
          </tbody>
        </table>
      ))}
    </section>
  )
}

function ReferenceOptions({ evidence }: { evidence: Evidence[] }) {
  return <label>Evidence references<select multiple name="evidence_ids" size={Math.min(5, Math.max(2, evidence.length))}>
    {evidence.map((item) => <option key={item.id} value={item.id}>{item.id} · {item.label ?? item.path} · {item.source_status}</option>)}
  </select></label>
}

function EvidenceForRequirement({ entry, report, revision, endpoint, onSaved }: {
  entry: Requirement; report: EvidenceReport; revision: number; endpoint: string; onSaved: () => void
}) {
  const [kind, setKind] = useState<EvidenceKind>('file')
  const evidence = report.evidence.filter((item) => item.requirement_id === entry.id)
  const claims = report.claims.filter((item) => item.requirement_id === entry.id)
  const decisions = report.verification_history.filter((item) => item.requirement_id === entry.id)
  const current = report.requirements.find((item) => item.id === entry.id)
  const key = { revision, requirement_id: entry.id }

  return (
    <details className="registry-item">
      <summary><strong>{entry.id}</strong> {entry.interpretation} <span className="form-note">{readable(current?.verification_status ?? 'pending')}</span></summary>
      <div className="registry-item-body">
        {current && current.recorded_status !== current.verification_status && <p className="coverage-note">Recorded {readable(current.recorded_status)}. Recheck the changed or unavailable evidence.</p>}
        {current?.note && <p>{current.note}</p>}
        {evidence.length ? <ul className="registry-list" aria-label={`${entry.id} evidence references`}>
          {evidence.map((item) => <li key={item.id}>
            <strong>{item.id} · {evidenceKinds[item.kind as EvidenceKind]} · {readable(item.source_status)}</strong>
            {item.label && <p>{item.label}</p>}
            <p><code>{item.path}</code> · Lines {item.start_line}–{item.end_line}</p>
            {item.locator && <p className="plain-text">{item.locator}</p>}
          </li>)}
        </ul> : <p className="form-note">No saved evidence references.</p>}
        {claims.length > 0 && <ul className="registry-list" aria-label={`${entry.id} claims`}>
          {claims.map((claim) => <li key={claim.id}>
            <strong>{claim.id} · {readable(claim.effective_classification)}</strong>
            <p>{claim.text}</p>
            {claim.classification !== claim.effective_classification && <p className="form-note">Recorded {readable(claim.classification)}. Evidence changed or is unavailable.</p>}
            {claim.evidence_refs.length > 0 && <p className="form-note">{claim.evidence_refs.join(', ')}</p>}
          </li>)}
        </ul>}
        <details>
          <summary>Add an evidence reference</summary>
          <RegistryForm action={`${endpoint}/references`} onSaved={onSaved} submit={(data) => ({
            ...key, kind, path: text(data, 'path'), start_line: Number(data.get('start')),
            end_line: Number(data.get('end')), label: text(data, 'label') || null,
            ...(kind === 'external' ? { locator: text(data, 'locator'), external_approved: data.has('approved') } : {}),
          })}>
            <label>Source type<select value={kind} onChange={(event) => setKind(event.currentTarget.value as EvidenceKind)}>
              {Object.entries(evidenceKinds).map(([value, name]) => <option key={value} value={value}>{name}</option>)}
            </select></label>
            <label>Project-relative path<input name="path" required maxLength={1024} /></label>
            <div className="form-fields">
              <label>First line<input name="start" type="number" min="1" step="1" required defaultValue="1" /></label>
              <label>Last line<input name="end" type="number" min="1" step="1" required defaultValue="1" /></label>
            </div>
            <label>Source label<input name="label" required={kind !== 'file'} maxLength={250} /></label>
            {kind === 'external' && <>
              <label>Source URL<input name="locator" type="url" required maxLength={1024} /></label>
              <label className="registry-checkbox"><input type="checkbox" name="approved" required /> I approve including this URL with the saved reference.</label>
            </>}
            <button className="button" type="submit">Save reference</button>
          </RegistryForm>
        </details>
        <details>
          <summary>Record a claim</summary>
          <RegistryForm action={`${endpoint}/claims`} onSaved={onSaved} submit={(data) => ({
            ...key, text: text(data, 'text'), classification: text(data, 'classification'), evidence_ids: data.getAll('evidence_ids'),
          })}>
            <label>Claim<textarea name="text" required rows={2} maxLength={1000} /></label>
            <label>Classification<select name="classification" defaultValue="unverified"><Options values={classes} /></select></label>
            {evidence.length > 0 && <ReferenceOptions evidence={evidence} />}
            <button className="button" type="submit">Save claim</button>
          </RegistryForm>
        </details>
        <details>
          <summary>Record verification</summary>
          <RegistryForm action={`${endpoint}/verification`} onSaved={onSaved} submit={(data) => ({
            ...key, note: text(data, 'note'), status: text(data, 'status'), evidence_ids: data.getAll('evidence_ids'),
          })}>
            <label>Verification status<select name="status" defaultValue={current?.verification_status ?? 'pending'}><Options values={statuses} /></select></label>
            <label>Verification note<textarea name="note" required rows={2} maxLength={1000} /></label>
            {evidence.length > 0 && <ReferenceOptions evidence={evidence} />}
            <button className="button" type="submit">Save verification</button>
          </RegistryForm>
          {decisions.length > 0 && <ul className="registry-list" aria-label={`${entry.id} verification history`}>
            {decisions.map((decision, index) => <li key={index}>
              <strong>{readable(decision.status)} · {decision.created_at} UTC</strong><p>{decision.note}</p>
              {decision.evidence_refs.length > 0 && <p className="form-note">{decision.evidence_refs.join(', ')}</p>}
            </li>)}
          </ul>}
        </details>
      </div>
    </details>
  )
}

export function RegistryWorkspace({ id, view, onApproved, focusedRequirement }: {
  id: string; view: 'requirements' | 'evidence'; onApproved: () => void; focusedRequirement?: string
}) {
  const [selected, setSelected] = useState<string>()
  const [comparison, setComparison] = useState('')
  const [reload, setReload] = useState(0)
  const endpoint = `/api/sessions/${id}`
  const requirementsUrl = `${endpoint}/requirements`
  const focusPinned = Boolean(focusedRequirement) && selected === undefined
  const latestResult = useHistoryRequest<Registry>(!selected ? requirementsUrl : null, reload)
  const latest = latestResult && 'data' in latestResult ? latestResult.data : undefined
  const olderPinned = focusPinned && latest?.pinned_revision !== latest?.revision ? latest?.pinned_revision : null
  const requestedRevision = selected || olderPinned
  const revisionResult = useHistoryRequest<Registry>(
    requestedRevision ? `${requirementsUrl}?revision=${requestedRevision}` : null, reload,
  )
  const registryResult = requestedRevision ? revisionResult : latestResult
  const registry = registryResult && 'data' in registryResult ? registryResult.data : undefined
  const revision = registry?.revision
  const comparing = view === 'requirements' && Boolean(revision && comparison && Number(comparison) !== revision)
  const evidenceResult = useHistoryRequest<EvidenceReport>(view === 'evidence' && revision ? `${endpoint}/evidence?revision=${revision}` : null, reload)

  function refresh() { setReload((count) => count + 1) }
  function updateRequirements() { setSelected(''); refresh() }

  return (
    <section className="sheet registry" aria-labelledby="registry-title">
      <header className="section-heading">
        <h3 id="registry-title">{view === 'requirements' ? 'Requirements' : 'Evidence'}</h3>
        <div className="session-actions">
          {registry && registry.revisions.length > 0 && (
            <label className="registry-revision">Revision<select value={revision ?? ''} onChange={(event) => {
              const next = event.currentTarget.value
              setSelected(next)
              if (next === comparison) setComparison('')
            }}>
              {[...registry.revisions].reverse().map(({ revision: number }) => <option key={number} value={number}>
                {number}{number === registry.current_revision ? ' · Latest' : ''}{number === registry.pinned_revision ? ' · Used for execution' : ''}
              </option>)}
            </select></label>
          )}
          {view === 'requirements' && registry && registry.revisions.length > 1 && (
            <label className="registry-revision">Compare with
              <select value={comparing ? comparison : ''} onChange={(event) => setComparison(event.currentTarget.value)}>
                <option value="">Off</option>
                {[...registry.revisions].reverse().filter((item) => item.revision !== revision).map((item) => (
                  <option key={item.revision} value={item.revision}>Revision {item.revision}</option>
                ))}
              </select>
            </label>
          )}
          <button type="button" className="button quiet" onClick={refresh}>{view === 'evidence' ? 'Recheck evidence' : 'Reload revisions'}</button>
        </div>
      </header>
      {!registryResult && <p className="registry-item-body form-note" role="status">Loading requirements…</p>}
      {registryResult && 'error' in registryResult && <p className="registry-item-body" role="alert">{registryResult.error}</p>}
      {registry && !revision && <p className="registry-item-body form-note">This session has no requirements registry.</p>}
      {registry?.pinned_revision && registry.current_revision !== registry.pinned_revision && (
        <p className="coverage-note">Saved results and exports use revision {registry.pinned_revision}.</p>
      )}
      {registry?.assumptions.length ? <div className="registry-item-body">
        <h4>Saved review assumptions</h4>
        <ul className="registry-list">{registry.assumptions.map((item) => <li key={item.id}>
          <strong>{item.id}{item.requirement_ids.length ? ` · ${item.requirement_ids.join(', ')}` : ''}</strong> {item.summary}
        </li>)}</ul>
      </div> : null}
      {registry && revision && (view === 'requirements'
        ? comparing
          ? <RevisionComparison url={`${requirementsUrl}?revision=${comparison}`} reload={reload} after={registry} />
          : <RequirementList key={revision} registry={registry} revision={revision} endpoint={endpoint}
              onSaved={updateRequirements} onApproved={onApproved} focusedRequirement={focusPinned ? focusedRequirement : undefined} />
        : <>
          <p className="registry-item-body form-note">Attach already saved project files. Record human verification separately from model coverage.</p>
          {!evidenceResult && <p className="registry-item-body form-note" role="status">Checking evidence…</p>}
          {evidenceResult && 'error' in evidenceResult && <p className="registry-item-body" role="alert">{evidenceResult.error}</p>}
          {evidenceResult && 'data' in evidenceResult && registry.entries.map((entry) =>
            <EvidenceForRequirement key={`${revision}-${entry.id}`} entry={entry} report={evidenceResult.data}
              revision={revision} endpoint={`${endpoint}/evidence`} onSaved={refresh} />,
          )}
        </>)}
    </section>
  )
}
