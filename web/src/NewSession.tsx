import { useEffect, useRef, useState } from 'react'
import type { FormEvent } from 'react'
import { useHistoryRequest } from './history'

const taskLimit = 3000
const textEncoder = new TextEncoder()

export function NewSession({ onStarted }: { onStarted: (id: string) => void }) {
  const [task, setTask] = useState('')
  const [chosenModel, setModel] = useState('')
  const [context, setContext] = useState(8192)
  const [mode, setMode] = useState<'local' | 'hybrid'>('local')
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState('')
  const [reload, setReload] = useState(0)
  const active = useRef(false)
  const inventory = useHistoryRequest<string[]>('/api/models', reload)
  const models = inventory && 'data' in inventory ? inventory.data : []
  const model = models.includes(chosenModel) ? chosenModel : (models[0] ?? '')
  const bytes = textEncoder.encode(task).length
  const valid = task.trim().length > 0 && bytes <= taskLimit && model !== ''

  useEffect(() => {
    active.current = true
    return () => { active.current = false }
  }, [])

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!valid || submitting) return
    setError('')
    setSubmitting(true)
    try {
      const response = await fetch('/api/sessions', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ task, model, context, mode }),
      })
      if (!response.ok) {
        const problem = await response.json() as { detail?: unknown }
        setError(typeof problem.detail === 'string' ? problem.detail : 'The session could not be started.')
        return
      }
      const result = await response.json() as { id: string }
      if (active.current && window.location.hash === '#new') onStarted(result.id)
    } catch {
      setError('The start response was lost. Refresh session history before trying again.')
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <div className="new-session">
      <header className="detail-heading">
        <h2>New session</h2>
        <p className="message">Generate an implementation prompt with an installed Ollama model.</p>
      </header>
      <form className="sheet run-form" onSubmit={(event) => void submit(event)}>
        <fieldset disabled={submitting}>
          <label htmlFor="task">Task</label>
          <textarea id="task" rows={6} required value={task} aria-describedby="task-size"
            aria-invalid={bytes > taskLimit || undefined} onChange={(event) => setTask(event.currentTarget.value)}
            placeholder="Describe the outcome and any constraints." />
          <p className="form-note" id="task-size">{bytes.toLocaleString()} / 3,000 UTF-8 bytes</p>
          <div className="form-fields">
            <label htmlFor="model">Ollama model
              <select id="model" value={model} disabled={!models.length} onChange={(event) => setModel(event.currentTarget.value)}>
                {!models.length && <option value="">{inventory ? 'No model available' : 'Loading models…'}</option>}
                {models.map((name) => <option key={name}>{name}</option>)}
              </select>
            </label>
            <label htmlFor="context">Context
              <select id="context" value={context} onChange={(event) => setContext(Number(event.currentTarget.value))}>
                <option value={8192}>8,192 tokens</option>
                <option value={16384}>16,384 tokens</option>
              </select>
            </label>
          </div>
          <label htmlFor="mode">Execution mode
            <select id="mode" value={mode} onChange={(event) => setMode(event.currentTarget.value === 'hybrid' ? 'hybrid' : 'local')}>
              <option value="local">Local only</option>
              <option value="hybrid">Hybrid with Codex</option>
            </select>
          </label>
          {mode === 'hybrid' && (
            <p className="form-note">Uses the installed Codex CLI with ChatGPT sign-in. Review and approve each of up to two requests before it is sent.</p>
          )}
          {inventory && !models.length && (
            <div className="form-message">
              <p>{'error' in inventory ? 'Start Ollama to load installed models.' : 'Install a model in Ollama, then reload the list.'}</p>
              <button type="button" className="button quiet" onClick={() => setReload((count) => count + 1)}>Reload models</button>
            </div>
          )}
          {error && <p className="coverage-note stale" role="alert">{error}</p>}
          <button type="submit" className="button" disabled={!valid || submitting}>
            {submitting ? 'Starting…' : (mode === 'local' ? 'Start local council' : 'Start hybrid council')}
          </button>
        </fieldset>
      </form>
    </div>
  )
}
