import { useState } from 'react'
import { useHistoryRequest } from './history'

type Agent = {
  id: string
  display_name: string
  role: string
  provider: string
  model: string
  [key: string]: unknown
}
type Catalog = { revision: number; agents: Agent[] }
type Editor = { mode: 'edit' | 'new' | 'import'; originalId?: string; text: string; baseRevision: number }

export function AgentManager() {
  const [reload, setReload] = useState(0)
  const [editor, setEditor] = useState<Editor>()
  const [saving, setSaving] = useState(false)
  const [message, setMessage] = useState('')
  const [error, setError] = useState('')
  const reply = useHistoryRequest<Catalog>('/api/agents', reload)
  const catalog = reply && 'data' in reply ? reply.data : undefined

  function openEditor(next: Omit<Editor, 'baseRevision'>) {
    if (!catalog) return
    setError('')
    setMessage('')
    setEditor({ ...next, baseRevision: catalog.revision })
  }

  function duplicate(agent: Agent, agents: Agent[]) {
    let id = `${agent.id.slice(0, 52)}-copy`
    for (let number = 2; agents.some((entry) => entry.id === id); number++) {
      id = `${agent.id.slice(0, 52)}-copy-${number}`
    }
    openEditor({ mode: 'new', text: JSON.stringify({ ...agent, id, display_name: `${agent.display_name} copy` }, null, 2) })
  }

  function download(data: Catalog) {
    const url = URL.createObjectURL(new Blob([JSON.stringify({ version: 1, agents: data.agents }) + '\n'], {
      type: 'application/json',
    }))
    const link = document.createElement('a')
    link.href = url
    link.download = `ai-council-agents-r${data.revision}.json`
    link.click()
    window.setTimeout(() => URL.revokeObjectURL(url), 1000)
  }

  async function save(data: Catalog, draft: Editor) {
    if (data.revision !== draft.baseRevision) {
      setError('The catalog changed while this draft was open. Reopen the editor from the current revision.')
      return
    }
    setError('')
    setSaving(true)
    try {
      const value = JSON.parse(draft.text)
      if (draft.mode === 'import' && (value?.version !== 1 || !Array.isArray(value.agents))) {
        throw new Error('Use an exported agent catalog with version 1 and an agents list.')
      }
      const agents = draft.mode === 'import' ? value.agents : draft.mode === 'new'
        ? [...data.agents, value] : data.agents.map((entry) => entry.id === draft.originalId ? value : entry)
      const response = await fetch('/api/agents', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ revision: draft.baseRevision, agents }),
      })
      const result = await response.json()
      if (!response.ok) throw new Error(typeof result.detail === 'string' ? result.detail : 'Could not save this catalog.')
      setEditor(undefined)
      setMessage(`Catalog revision ${result.revision} saved.`)
      setReload((previous) => previous + 1)
    } catch (failure) {
      setError(failure instanceof SyntaxError ? 'Enter valid JSON.' : failure instanceof Error ? failure.message : 'Could not save this catalog.')
    } finally {
      setSaving(false)
    }
  }

  return (
    <section aria-labelledby="agents-title">
      <header className="detail-heading">
        <p className="eyebrow">Role Configuration</p>
        <h2 id="agents-title">Agent Manager</h2>
        <p className="model-line">New sessions pin the current catalog revision. Customized role instructions, models, timeouts, and generation settings apply directly to matching runtime stages while preserving existing sessions.</p>
      </header>
      {reply && 'error' in reply && <p className="coverage-note stale" data-severity="err" role="alert">{reply.error}</p>}
      {!reply && <p className="message" role="status">Loading agent catalog…</p>}
      {message && <p className="run-progress" role="status">{message}</p>}
      {catalog && (
        <section className="sheet">
          <div className="section-heading">
            <h3>Profiles · revision {catalog.revision}</h3>
            <div className="session-actions">
              <button type="button" className="button" disabled={saving} onClick={() => openEditor({
                mode: 'new', text: JSON.stringify({ ...catalog.agents[0], id: '', display_name: '', role: '', instructions: '' }, null, 2),
              })}>New profile</button>
              <button type="button" className="button quiet" disabled={saving}
                onClick={() => openEditor({ mode: 'import', text: '' })}>Import catalog</button>
              <button type="button" className="button quiet" onClick={() => download(catalog)}>Export catalog</button>
            </div>
          </div>
          {editor && (
            <form className="run-form" onSubmit={(event) => { event.preventDefault(); void save(catalog, editor) }}>
              <fieldset disabled={saving} className="sub-fieldset">
                <legend>{editor.mode === 'import' ? 'Replace the catalog with an exported JSON file' : 'Profile configuration'}</legend>
                {editor.mode === 'import' && <label>Open a JSON file
                  <input type="file" accept=".json,application/json" onChange={async (event) => {
                    const file = event.currentTarget.files?.[0]
                    if (!file) return
                    if (file.size > 100_000) { setError('The catalog file is too large.'); return }
                    try {
                      const text = await file.text()
                      setEditor((current) => current?.mode === 'import' ? { ...current, text } : current)
                    } catch { setError('Could not read the catalog file.') }
                  }} />
                </label>}
                <label>Configuration JSON
                  <textarea className="mono-input" rows={13} spellCheck={false} required value={editor.text}
                    onChange={(event) => setEditor({ ...editor, text: event.currentTarget.value })} />
                </label>
                {error && <p className="coverage-note stale" data-severity="err" role="alert">{error}</p>}
                <div className="session-actions">
                  <button type="submit" className="button">{editor.mode === 'import' ? 'Import and replace catalog' : 'Save profile'}</button>
                  <button type="button" className="button quiet" onClick={() => setEditor(undefined)}>Cancel</button>
                  <button type="button" className="button quiet" onClick={() => setReload((previous) => previous + 1)}>Reload catalog</button>
                </div>
              </fieldset>
            </form>
          )}
          <ul className="agent-list">
            {catalog.agents.map((agent) => (
              <li className="agent-row" key={agent.id}>
                <div>
                  <strong>{agent.display_name}</strong>
                  <p className="model-line mono-meta">{agent.provider} · {agent.model}</p>
                </div>
                <div className="session-actions">
                  <button type="button" className="button quiet" disabled={saving} onClick={() => openEditor({
                    mode: 'edit', originalId: agent.id, text: JSON.stringify(agent, null, 2),
                  })}>Edit <span className="sr-only">{agent.display_name}</span></button>
                  <button type="button" className="button quiet" disabled={saving}
                    onClick={() => duplicate(agent, catalog.agents)}>Duplicate <span className="sr-only">{agent.display_name}</span></button>
                </div>
              </li>
            ))}
          </ul>
        </section>
      )}
    </section>
  )
}
