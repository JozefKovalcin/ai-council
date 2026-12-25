import { useEffect, useState } from 'react'
import type { FormEvent } from 'react'
import { useHistoryRequest } from './history'
import { HashBadge } from './components/HashBadge'
import './ProjectContext.css'

type PathKind = 'file' | 'directory' | 'diff'
type Selection = { kind: PathKind; path: string } | { kind: 'prompt'; text: string }
type Scope = 'local_only' | 'cloud_allowed'
type Tree = { directory: string; truncated: boolean; entries: { path: string; kind: 'directory' | 'file'; bytes: number | null }[] }
type ContextPreview = { sha256: string; bytes: number; items: { kind: string; path: string | null; text: string; sha256: string; bytes: number }[] }
type Snapshot = { id: number; sha256: string; bytes: number; scope: Scope; created_at: string }

const endpoint = '/api/project-context'
const maxBytes = 12000
const maxItems = 32
const kinds: Record<PathKind, string> = { file: 'File', directory: 'Directory', diff: 'Working diff' }
const scopes: Record<Scope, string> = { local_only: 'Local only', cloud_allowed: 'Eligible for Codex approval' }

async function post<T>(action: string, value: unknown, signal?: AbortSignal): Promise<T> {
  const response = await fetch(`${endpoint}/${action}`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(value), signal,
  })
  if (!response.ok) {
    const problem = await response.json() as { detail?: unknown }
    throw new Error(typeof problem.detail === 'string' ? problem.detail : 'Project context is unavailable.')
  }
  return response.json() as Promise<T>
}

function showControls(value: string) {
  return value.replace(/[\p{Cc}\p{Cf}\p{Zl}\p{Zp}]/gu, (character) => {
    if ('\r\n\t\u200c\u200d'.includes(character)) return character
    return `\\u{${character.codePointAt(0)?.toString(16)}}`
  })
}

export function ContextPicker() {
  const result = useHistoryRequest<Snapshot[]>(`${endpoint}/snapshots`, 0)
  const snapshots = result && 'data' in result ? result.data : []
  return (
    <div className="context-picker">
      <label>Project context
        <select name="context_snapshot_id" defaultValue="">
          <option value="">No project context</option>
          {snapshots.map((item) => <option value={item.id} key={item.id}>
            #{item.id} · {item.sha256.slice(0, 12)} · {item.bytes.toLocaleString()} bytes · {scopes[item.scope]}
          </option>)}
        </select>
      </label>
      {result && 'error' in result && <p className="form-note" role="status">Saved snapshots are unavailable.</p>}
      <p className="form-note">The snapshot shares the Ollama context with the task and workflow. Hybrid runs require a snapshot eligible for Codex approval.</p>
    </div>
  )
}

export function ProjectContext() {
  const [directory, setDirectory] = useState('.')
  const [filters, setFilters] = useState('')
  const [appliedFilters, setAppliedFilters] = useState<string[]>([])
  const [tree, setTree] = useState<Tree>()
  const [treeError, setTreeError] = useState('')
  const [manualPath, setManualPath] = useState('')
  const [manualKind, setManualKind] = useState<PathKind>('file')
  const [prompt, setPrompt] = useState('')
  const [selections, setSelections] = useState<Selection[]>([])
  const [budget, setBudget] = useState(String(maxBytes))
  const [preview, setPreview] = useState<{ signature: string; result: ContextPreview }>()
  const [scope, setScope] = useState<Scope>('local_only')
  const [pending, setPending] = useState<'preview' | 'save'>()
  const [error, setError] = useState('')
  const [saved, setSaved] = useState<Snapshot>()

  const filtersValid = appliedFilters.length <= 16 && appliedFilters.every((item) => item.length <= 200)
  const filtersPending = filters.split(/\r?\n/).map((part) => part.trim()).filter(Boolean).join('\n') !== appliedFilters.join('\n')
  const previewInput = { selections, patterns: appliedFilters, budget: Number(budget) }
  const signature = JSON.stringify(previewInput)
  const valid = filtersValid && !filtersPending && selections.length > 0 && Number.isInteger(previewInput.budget)
    && previewInput.budget >= 1 && previewInput.budget <= maxBytes
  const currentPreview = preview?.signature === signature ? preview.result : undefined
  const parent = directory === '.' ? '.' : (directory.split('/').slice(0, -1).join('/') || '.')

  useEffect(() => {
    if (!filtersValid) return
    const request = new AbortController()
    setTree(undefined)
    setTreeError('')
    void post<Tree>('tree', { path: directory, patterns: appliedFilters }, request.signal)
      .then((result) => { if (!request.signal.aborted) setTree(result) })
      .catch((failure: Error) => { if (!request.signal.aborted) setTreeError(failure.message) })
    return () => request.abort()
  }, [directory, appliedFilters, filtersValid])

  function add(selection: Selection) {
    setError('')
    setSaved(undefined)
    setSelections((items) => {
      if (items.length >= maxItems || items.some((item) => JSON.stringify(item) === JSON.stringify(selection))) return items
      return [...items, selection]
    })
  }

  function applyFilters(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    setAppliedFilters(filters.split(/\r?\n/).map((part) => part.trim()).filter(Boolean))
    setSaved(undefined)
  }

  async function review() {
    setError('')
    setSaved(undefined)
    setPreview(undefined)
    setPending('preview')
    try { setPreview({ signature, result: await post<ContextPreview>('preview', previewInput) }) }
    catch (failure) { setError(failure instanceof Error ? failure.message : 'Could not preview project context.') }
    finally { setPending(undefined) }
  }

  async function save() {
    if (!currentPreview) return
    setError('')
    setPending('save')
    try {
      const snapshot = await post<Snapshot>('snapshots', { ...previewInput, expected_sha256: currentPreview.sha256, scope })
      setSaved(snapshot)
    } catch (failure) {
      setPreview(undefined)
      setError(failure instanceof Error ? failure.message : 'Could not save this snapshot.')
    } finally { setPending(undefined) }
  }

  return (
    <>
      <header className="detail-heading">
        <p className="eyebrow">Context Snapshots</p>
        <h2>Project context</h2>
        <p className="model-line">Select local files, diffs, or prompts into an immutable SHA-256 pinned snapshot before attaching them to a deliberation.</p>
      </header>
      <div className="context-grid">
        <section className="sheet context-panel" aria-labelledby="context-files">
          <header className="section-heading"><h3 id="context-files">Project files</h3></header>
          <div className="context-body">
            <form className="context-fields" onSubmit={applyFilters}>
              <label>Additional ignore patterns<textarea value={filters} rows={2} maxLength={3216}
                onChange={(event) => setFilters(event.currentTarget.value)} placeholder="One glob pattern per line" /></label>
              <button type="submit" className="button quiet" disabled={!!pending}>Apply exclusions</button>
            </form>
            {!filtersValid && <p className="coverage-note" role="alert">Use up to 16 patterns with at most 200 characters each.</p>}
            <div className="context-row">
              <button type="button" className="button quiet" disabled={directory === '.' || !!pending} onClick={() => setDirectory(parent)}>Up</button>
              <code>{showControls(directory)}</code>
            </div>
            {treeError && <p className="coverage-note" role="alert">{treeError}</p>}
            {filtersValid && !tree && !treeError && <p className="form-note" role="status">Loading project files…</p>}
            {tree?.truncated && <p className="form-note">Showing the first 256 entries. Add another permitted path below.</p>}
            {tree && !tree.entries.length && <p className="form-note">No eligible entries in this directory.</p>}
            <ul className="context-tree" aria-label="Directory contents">
              {tree?.entries.map((item) => <li key={item.path}>
                {item.kind === 'directory'
                  ? <button type="button" className="context-directory" disabled={!!pending} onClick={() => setDirectory(item.path)}>{showControls(item.path.split('/').at(-1) ?? '')}</button>
                  : <span>{showControls(item.path.split('/').at(-1) ?? '')} <small>{item.bytes?.toLocaleString()} B</small></span>}
                <div className="context-row">
                  <button type="button" className="button quiet" disabled={!!pending || selections.length >= maxItems}
                    aria-label={`Select ${showControls(item.path)}`} onClick={() => add({ kind: item.kind, path: item.path })}>Select</button>
                  {item.kind === 'file' && <button type="button" className="button quiet" disabled={!!pending || selections.length >= maxItems}
                    aria-label={`Select diff for ${showControls(item.path)}`} onClick={() => add({ kind: 'diff', path: item.path })}>Diff</button>}
                </div>
              </li>)}
            </ul>
            <form className="context-fields context-manual" onSubmit={(event) => {
              event.preventDefault()
              if (!manualPath.trim()) return
              add({ kind: manualKind, path: manualPath.trim() })
              setManualPath('')
            }}>
              <label>Project-relative path<input required value={manualPath} maxLength={400} onChange={(event) => setManualPath(event.currentTarget.value)} /></label>
              <label>Source type<select value={manualKind} onChange={(event) => setManualKind(event.currentTarget.value as PathKind)}>
                {Object.entries(kinds).map(([kind, label]) => <option value={kind} key={kind}>{label}</option>)}
              </select></label>
              <button type="submit" className="button quiet" disabled={!manualPath.trim() || !!pending || selections.length >= maxItems}>Add path</button>
            </form>
          </div>
        </section>
        <section className="sheet context-panel" aria-labelledby="selected-context">
          <header className="section-heading"><h3 id="selected-context">Selected context</h3><span className="form-note">{selections.length} / {maxItems}</span></header>
          <div className="context-body context-fields">
            <ul className="context-selection">
              {selections.map((item, index) => <li key={JSON.stringify(item)}>
                {item.kind === 'prompt' ? <p><strong>Pasted prompt</strong> · {showControls(item.text.slice(0, 75))}</p>
                  : <p><strong>{kinds[item.kind]}</strong> · {showControls(item.path)}</p>}
                <button type="button" className="button quiet" disabled={!!pending} aria-label={`Remove selection ${index + 1}`}
                  onClick={() => { setSelections(selections.filter((_, position) => position !== index)); setSaved(undefined) }}>Remove</button>
              </li>)}
            </ul>
            <label>Pasted prompt<textarea value={prompt} maxLength={maxBytes} rows={3} disabled={!!pending} onChange={(event) => setPrompt(event.currentTarget.value)} /></label>
            <button type="button" className="button quiet" disabled={!prompt.trim() || !!pending || selections.length >= maxItems}
              onClick={() => { add({ kind: 'prompt', text: prompt }); setPrompt('') }}>Add prompt</button>
            <label>Snapshot byte limit<input type="number" min="1" max={maxBytes} step="1" value={budget} disabled={!!pending}
              onChange={(event) => { setBudget(event.currentTarget.value); setSaved(undefined) }} /></label>
            {filtersPending && <p className="form-note">Apply your updated exclusions before previewing or saving.</p>}
            <button type="button" className="button" disabled={!valid || !!pending} onClick={() => void review()}>
              {pending === 'preview' ? 'Preparing preview…' : 'Preview selection'}
            </button>
          </div>
        </section>
      </div>
      {error && <p className="coverage-note stale" role="alert">{error}</p>}
      {currentPreview && <section className="sheet context-panel" aria-labelledby="context-preview">
        <header className="section-heading">
          <h3 id="context-preview">Snapshot preview</h3>
          <div className="session-actions">
            <HashBadge value={currentPreview.sha256} prefix="SHA-256" />
            <span className="form-note mono-meta">{currentPreview.bytes.toLocaleString()} UTF-8 bytes</span>
          </div>
        </header>
        <div className="context-body context-fields">
          {currentPreview.items.map((item) => <div key={item.sha256} className="context-preview-item">
            <h4>{item.path ? showControls(item.path) : 'Pasted prompt'} <small>{item.kind} · {item.bytes.toLocaleString()} B</small></h4>
            <pre className="plain-text" dir="ltr">{showControls(item.text)}</pre>
          </div>)}
          <label>Snapshot scope<select value={scope} disabled={!!pending} onChange={(event) => { setScope(event.currentTarget.value as Scope); setSaved(undefined) }}>
            <option value="local_only">Local only</option><option value="cloud_allowed">Eligible for Codex approval</option>
          </select></label>
          {scope === 'cloud_allowed' && <p className="form-note">This choice makes the snapshot available to hybrid sessions. Each Codex request still needs separate approval of its exact payload.</p>}
          <button type="button" className="button" disabled={!!pending || !!saved || !valid} onClick={() => void save()}>{pending === 'save' ? 'Saving snapshot…' : 'Save reviewed snapshot'}</button>
          {saved && <p role="status">Snapshot #{saved.id} saved. <a href="#new">Use it in a new session</a>.</p>}
        </div>
      </section>}
    </>
  )
}
