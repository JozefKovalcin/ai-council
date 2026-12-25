import { useState } from 'react'
import { providerLabels, type ProviderId } from './history'

type CustomAgent = {
  role: string
  provider: ProviderId
  model: string
  context_budget: number
  timeout: number
  max_retries: number
}

type CustomRound = {
  reviewer: string
  rebuttal: string
  reviser: string
}

type CustomRecipe = {
  agents: Record<string, CustomAgent>
  proposals: string[]
  rounds: CustomRound[]
  synthesis: string
  verification: string[]
  limits: { local_calls: number; cloud_calls: number; session_timeout: number }
  dependencies?: Record<string, string[]>
}

type CompiledStage = {
  id: string
  node: string
  round: number | null
  agent_slot: string
  provider: ProviderId
  model: string
  context_budget: number
  timeout: number
  max_retries: number
  requires: string[]
}

type CompiledPlan = {
  stages: CompiledStage[]
  limits: { local_calls: number; cloud_calls: number; session_timeout: number }
  planned_local_calls: number
  planned_cloud_calls: number
}

const starterLocal: CustomRecipe = {
  agents: {
    lead: { role: 'lead-architect', provider: 'ollama', model: 'gemma4:12b', context_budget: 8192, timeout: 120, max_retries: 0 },
    analyst: { role: 'independent-analyst', provider: 'ollama', model: 'gpt-oss:20b', context_budget: 8192, timeout: 120, max_retries: 0 },
    reviewer: { role: 'critical-reviewer', provider: 'ollama', model: 'gpt-oss:20b', context_budget: 8192, timeout: 120, max_retries: 0 },
    reviser: { role: 'prompt-engineer', provider: 'ollama', model: 'gemma4:12b', context_budget: 8192, timeout: 120, max_retries: 0 },
    synthesizer: { role: 'synthesis-agent', provider: 'ollama', model: 'gemma4:12b', context_budget: 8192, timeout: 120, max_retries: 0 },
    judge: { role: 'final-judge', provider: 'ollama', model: 'gpt-oss:20b', context_budget: 8192, timeout: 120, max_retries: 0 },
  },
  proposals: ['lead', 'analyst'],
  rounds: [{ reviewer: 'reviewer', rebuttal: 'lead', reviser: 'reviser' }],
  synthesis: 'synthesizer',
  verification: ['judge'],
  limits: { local_calls: 7, cloud_calls: 0, session_timeout: 840 },
}

const starterBalanced: CustomRecipe = {
  agents: {
    lead: { role: 'lead-architect', provider: 'ollama', model: 'gemma4:12b', context_budget: 8192, timeout: 120, max_retries: 0 },
    analyst: { role: 'independent-analyst', provider: 'codex', model: 'gpt-6.2-sol', context_budget: 8192, timeout: 120, max_retries: 0 },
    reviewer: { role: 'critical-reviewer', provider: 'ollama', model: 'gpt-oss:20b', context_budget: 8192, timeout: 120, max_retries: 0 },
    reviser: { role: 'prompt-engineer', provider: 'ollama', model: 'gemma4:12b', context_budget: 8192, timeout: 120, max_retries: 0 },
    synthesizer: { role: 'synthesis-agent', provider: 'codex', model: 'gpt-6.2-sol', context_budget: 8192, timeout: 120, max_retries: 0 },
    judge: { role: 'final-judge', provider: 'ollama', model: 'gpt-oss:20b', context_budget: 8192, timeout: 120, max_retries: 0 },
  },
  proposals: ['lead', 'analyst'],
  rounds: [{ reviewer: 'reviewer', rebuttal: 'lead', reviser: 'reviser' }],
  synthesis: 'synthesizer',
  verification: ['judge'],
  limits: { local_calls: 5, cloud_calls: 2, session_timeout: 840 },
}

const starterMultiCloud: CustomRecipe = {
  agents: {
    lead: { role: 'lead-architect', provider: 'ollama', model: 'gemma4:12b', context_budget: 8192, timeout: 120, max_retries: 0 },
    analyst: { role: 'independent-analyst', provider: 'gemini', model: 'gemini-2.5-pro', context_budget: 8192, timeout: 120, max_retries: 0 },
    reviewer: { role: 'critical-reviewer', provider: 'ollama', model: 'gpt-oss:20b', context_budget: 8192, timeout: 120, max_retries: 0 },
    reviser: { role: 'prompt-engineer', provider: 'ollama', model: 'gemma4:12b', context_budget: 8192, timeout: 120, max_retries: 0 },
    synthesizer: { role: 'synthesis-agent', provider: 'claude', model: 'sonnet', context_budget: 8192, timeout: 120, max_retries: 0 },
    judge: { role: 'final-judge', provider: 'ollama', model: 'gpt-oss:20b', context_budget: 8192, timeout: 120, max_retries: 0 },
  },
  proposals: ['lead', 'analyst'],
  rounds: [{ reviewer: 'reviewer', rebuttal: 'lead', reviser: 'reviser' }],
  synthesis: 'synthesizer',
  verification: ['judge'],
  limits: { local_calls: 5, cloud_calls: 2, session_timeout: 840 },
}

const providerOptions: ProviderId[] = ['ollama', 'codex', 'claude', 'gemini', 'kimi']
const roleOptions = [
  'lead-architect', 'independent-analyst', 'critical-reviewer', 'devils-advocate',
  'requirements-auditor', 'technical-reviewer', 'evidence-verifier', 'prompt-engineer',
  'synthesis-agent', 'final-judge',
]

export function WorkflowEditor({ onStarted }: { onStarted: (id: string) => void }) {
  const [recipe, setRecipe] = useState<CustomRecipe>(starterLocal)
  const [jsonText, setJsonText] = useState(() => JSON.stringify(starterLocal, null, 2))
  const [task, setTask] = useState('')
  const [plan, setPlan] = useState<CompiledPlan | null>(null)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)

  function applyRecipe(next: CustomRecipe) {
    setRecipe(next)
    setJsonText(JSON.stringify(next, null, 2))
    setPlan(null)
    setError('')
  }

  function updateLimit(key: keyof CustomRecipe['limits'], value: number) {
    applyRecipe({ ...recipe, limits: { ...recipe.limits, [key]: value } })
  }

  function updateAgent(slot: string, patch: Partial<CustomAgent>) {
    applyRecipe({
      ...recipe,
      agents: { ...recipe.agents, [slot]: { ...recipe.agents[slot], ...patch } },
    })
  }

  function parseActiveRecipe(): CustomRecipe | null {
    try {
      const parsed = JSON.parse(jsonText) as CustomRecipe
      setRecipe(parsed)
      return parsed
    } catch {
      setError('Enter valid JSON for the custom workflow recipe.')
      return null
    }
  }

  async function previewPlan() {
    const active = parseActiveRecipe()
    if (!active) return
    setBusy(true)
    setError('')
    setPlan(null)
    try {
      const response = await fetch('/api/workflow-plans/preview', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ preset: 'custom', custom: active }),
      })
      const data = await response.json() as { plan?: CompiledPlan; detail?: unknown }
      if (!response.ok || !data.plan) {
        setError(typeof data.detail === 'string' ? data.detail : 'Could not validate this workflow recipe.')
        return
      }
      setPlan(data.plan)
    } catch {
      setError('Could not validate this workflow recipe.')
    } finally {
      setBusy(false)
    }
  }

  async function startWorkflow() {
    const active = parseActiveRecipe()
    if (!active || !task.trim()) return
    setBusy(true)
    setError('')
    try {
      const response = await fetch('/api/sessions/preset', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ preset: 'custom', task, custom: active }),
      })
      const data = await response.json() as { id?: string; detail?: unknown }
      if (!response.ok || !data.id) {
        setError(typeof data.detail === 'string' ? data.detail : 'Could not start the custom workflow.')
        return
      }
      onStarted(data.id)
    } catch {
      setError('The start response was lost. Refresh session history before retrying.')
    } finally {
      setBusy(false)
    }
  }

  return (
    <section aria-labelledby="workflow-editor-title">
      <header className="detail-heading">
        <p className="eyebrow">Custom DAG Editor</p>
        <h2 id="workflow-editor-title">Workflow Editor</h2>
        <p className="model-line">Design, validate, and run a custom multi-agent council workflow with explicit budgets and dependencies.</p>
      </header>
      <div className="sheet run-form">
        <div className="session-actions">
          <button type="button" className="button quiet" disabled={busy} onClick={() => applyRecipe(starterLocal)}>
            Load Local Only starter
          </button>
          <button type="button" className="button quiet" disabled={busy} onClick={() => applyRecipe(starterBalanced)}>
            Load Balanced starter
          </button>
          <button type="button" className="button quiet" disabled={busy} onClick={() => applyRecipe(starterMultiCloud)}>
            Load Multi-Cloud starter
          </button>
        </div>

        <fieldset disabled={busy} className="sub-fieldset">
          <legend>Execution limits</legend>
          <div className="form-fields-3">
            <label htmlFor="custom-local-calls">Local calls limit
              <input id="custom-local-calls" type="number" min={0} max={32} value={recipe.limits.local_calls}
                onChange={(event) => updateLimit('local_calls', Number(event.currentTarget.value))} />
            </label>
            <label htmlFor="custom-cloud-calls">Cloud calls limit
              <input id="custom-cloud-calls" type="number" min={0} max={6} value={recipe.limits.cloud_calls}
                onChange={(event) => updateLimit('cloud_calls', Number(event.currentTarget.value))} />
            </label>
            <label htmlFor="custom-session-timeout">Session timeout (s)
              <input id="custom-session-timeout" type="number" min={1} max={7200} value={recipe.limits.session_timeout}
                onChange={(event) => updateLimit('session_timeout', Number(event.currentTarget.value))} />
            </label>
          </div>
        </fieldset>

        <fieldset disabled={busy}>
          <legend>Agent slots</legend>
          <div className="table-scroll">
            <table className="data-table">
              <thead>
                <tr>
                  <th scope="col">Slot</th>
                  <th scope="col">Role</th>
                  <th scope="col">Provider</th>
                  <th scope="col">Model</th>
                  <th scope="col">Context</th>
                  <th scope="col">Timeout (s)</th>
                </tr>
              </thead>
              <tbody>
                {Object.entries(recipe.agents).map(([slot, agent]) => (
                  <tr key={slot}>
                    <th scope="row">{slot}</th>
                    <td>
                      <select aria-label={`${slot} role`} value={agent.role}
                        onChange={(event) => updateAgent(slot, { role: event.currentTarget.value })}>
                        {roleOptions.map((role) => <option key={role} value={role}>{role}</option>)}
                      </select>
                    </td>
                    <td>
                      <select aria-label={`${slot} provider`} value={agent.provider}
                        onChange={(event) => updateAgent(slot, { provider: event.currentTarget.value as ProviderId })}>
                        {providerOptions.map((provider) => (
                          <option key={provider} value={provider}>{providerLabels[provider] ?? provider}</option>
                        ))}
                      </select>
                    </td>
                    <td>
                      <input aria-label={`${slot} model`} type="text" value={agent.model}
                        onChange={(event) => updateAgent(slot, { model: event.currentTarget.value })} />
                    </td>
                    <td>
                      <input aria-label={`${slot} context`} type="number" min={4096} max={32768} step={4096}
                        value={agent.context_budget}
                        onChange={(event) => updateAgent(slot, { context_budget: Number(event.currentTarget.value) })} />
                    </td>
                    <td>
                      <input aria-label={`${slot} timeout`} type="number" min={1} max={900}
                        value={agent.timeout}
                        onChange={(event) => updateAgent(slot, { timeout: Number(event.currentTarget.value) })} />
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </fieldset>

        <details className="sheet preset-preview">
          <summary>Recipe JSON (advanced dependencies)</summary>
          <div className="disclosure-body">
            <label htmlFor="custom-recipe-json">Workflow recipe JSON</label>
            <textarea className="mono-input" id="custom-recipe-json" rows={14} spellCheck={false} value={jsonText}
              onChange={(event) => {
                setJsonText(event.currentTarget.value)
                setPlan(null)
                setError('')
              }} />
          </div>
        </details>

        <div className="session-actions">
          <button type="button" className="button quiet" disabled={busy} onClick={() => void previewPlan()}>
            Validate &amp; preview plan
          </button>
        </div>

        {error && <p className="coverage-note stale" data-severity="err" role="alert">{error}</p>}

        {plan && (
          <div className="preset-result" role="status">
            <p className="run-progress">
              Plan valid: up to {plan.planned_local_calls} local calls and {plan.planned_cloud_calls} cloud calls.
              {' '}Session timeout limit {plan.limits.session_timeout.toLocaleString()} s.
            </p>
            <ol className="preset-stages" aria-label="Compiled custom stages">
              {plan.stages.map((stage) => (
                <li key={stage.id}>
                  <strong className="mono-meta">{stage.id}</strong>
                  <span className="form-note mono-meta">
                    {providerLabels[stage.provider] ?? stage.provider} · {stage.model} · {stage.context_budget.toLocaleString()} tokens
                  </span>
                </li>
              ))}
            </ol>
          </div>
        )}

        <form className="preset-result" onSubmit={(event) => {
          event.preventDefault()
          void startWorkflow()
        }}>
          <fieldset disabled={busy}>
            <label htmlFor="custom-workflow-task">Custom workflow task</label>
            <textarea id="custom-workflow-task" rows={4} required value={task}
              onChange={(event) => setTask(event.currentTarget.value)}
              placeholder="Describe the objective for this custom workflow." />
            <button type="submit" className="button" disabled={!task.trim() || busy}>
              {busy ? 'Starting…' : 'Start custom workflow'}
            </button>
          </fieldset>
        </form>
      </div>
    </section>
  )
}
