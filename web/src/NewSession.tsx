import { useEffect, useRef, useState } from 'react'
import type { FormEvent } from 'react'
import {
  providerLabels, useHistoryRequest, workflowTemplateLabels,
  type CloudProviderId, type CouncilMemberConfig, type ProviderId, type ProviderInfo,
  type ProvidersResponse, type WorkflowTemplate,
} from './history'
import { ContextPicker } from './ProjectContext'
import { WorkflowPresetPreview } from './WorkflowPresetPreview'

const taskLimit = 3000
const textEncoder = new TextEncoder()

const fallbackCloudProviders: ProviderInfo[] = [
  {
    id: 'codex', display_name: 'Codex', kind: 'cloud', destination: 'Codex via ChatGPT',
    status: 'unknown', version: null, default_model: 'gpt-6.2-sol', models: ['gpt-6.2-sol'],
    supports_reasoning_effort: true,
  },
  {
    id: 'claude', display_name: 'Claude', kind: 'cloud', destination: 'Claude via Claude Code CLI',
    status: 'unknown', version: null, default_model: 'sonnet',
    models: ['sonnet', 'opus', 'haiku', 'claude-sonnet-4-6', 'claude-opus-4-6', 'claude-haiku-4-5'],
    supports_reasoning_effort: false,
  },
  {
    id: 'gemini', display_name: 'Gemini', kind: 'cloud', destination: 'Gemini via Gemini CLI',
    status: 'unknown', version: null, default_model: 'gemini-2.5-pro',
    models: ['gemini-2.5-pro', 'gemini-2.5-flash', 'gemini-3-pro-preview', 'gemini-3-flash-preview'],
    supports_reasoning_effort: false,
  },
  {
    id: 'kimi', display_name: 'Kimi', kind: 'cloud', destination: 'Kimi via Kimi CLI',
    status: 'unknown', version: null, default_model: 'kimi-k2.5',
    models: ['kimi-k2.5', 'kimi-k2-thinking', 'kimi-k2'],
    supports_reasoning_effort: false,
  },
]

const statusLabels: Record<string, string> = {
  available: 'Available',
  provider_unavailable: 'CLI not detected',
  provider_authentication: 'Sign-in required',
  unsupported_capability: 'Unsupported version',
  provider_timeout: 'Timed out',
  unknown: 'Status unknown',
}

type MemberDraft = {
  enabled: boolean
  model: string
  role: 'proposer' | 'reviewer'
}

export function WorkflowTemplateSelect() {
  return (
    <label>Workflow template
      <select name="template" defaultValue="master_prompt">
        {(Object.entries(workflowTemplateLabels) as [WorkflowTemplate, string][]).map(([value, label]) => (
          <option key={value} value={value}>{label}</option>
        ))}
      </select>
    </label>
  )
}

export function NewSession({ onStarted }: { onStarted: (id: string) => void }) {
  const [task, setTask] = useState('')
  const [requirementText, setRequirementText] = useState('')
  const [chosenModel, setModel] = useState('')
  const [context, setContext] = useState(8192)
  const [mode, setMode] = useState<'local' | 'hybrid'>('local')
  const [brainProvider, setBrainProvider] = useState<ProviderId>('ollama')
  const [brainModel, setBrainModel] = useState('')
  const [brainEffort, setBrainEffort] = useState<'' | 'low' | 'medium' | 'high'>('')
  const [allowFallback, setAllowFallback] = useState(false)
  const [members, setMembers] = useState<Record<CloudProviderId, MemberDraft>>({
    codex: { enabled: false, model: 'gpt-6.2-sol', role: 'proposer' },
    claude: { enabled: false, model: 'sonnet', role: 'proposer' },
    gemini: { enabled: false, model: 'gemini-2.5-pro', role: 'reviewer' },
    kimi: { enabled: false, model: 'kimi-k2.5', role: 'reviewer' },
  })
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState('')
  const [reload, setReload] = useState(0)
  const active = useRef(false)
  const inventory = useHistoryRequest<string[]>('/api/models', reload)
  const providerData = useHistoryRequest<ProvidersResponse>('/api/providers', reload)
  const models = inventory && 'data' in inventory ? inventory.data : []
  const cloudProviders = (
    providerData && 'data' in providerData
      ? providerData.data.providers.filter((item) => item.kind === 'cloud')
      : fallbackCloudProviders
  )
  const model = models.includes(chosenModel) ? chosenModel : (models[0] ?? '')
  const selectedBrainInfo = cloudProviders.find((item) => item.id === brainProvider)
  const brainModels = brainProvider === 'ollama' ? models : (selectedBrainInfo?.models ?? [])
  const resolvedBrainModel = brainModels.includes(brainModel) ? brainModel : (
    brainProvider === 'ollama' ? model : (selectedBrainInfo?.default_model ?? brainModels[0] ?? '')
  )
  const activeMembers: CouncilMemberConfig[] = cloudProviders
    .filter((item) => members[item.id as CloudProviderId]?.enabled)
    .map((item) => {
      const draft = members[item.id as CloudProviderId]
      const chosen = item.models.includes(draft.model) ? draft.model : (item.default_model ?? item.models[0])
      return {
        provider: item.id as CloudProviderId,
        model: chosen,
        role: draft.role,
      }
    })
  const customRouting = brainProvider !== 'ollama' || activeMembers.length > 0 || (
    resolvedBrainModel !== '' && resolvedBrainModel !== model
  )
  const usesCloud = customRouting
    ? (brainProvider !== 'ollama' || activeMembers.length > 0)
    : mode === 'hybrid'
  const cloudSummary: string[] = []
  for (const member of activeMembers) {
    cloudSummary.push(`${providerLabels[member.provider]} (${member.role})`)
  }
  if (brainProvider !== 'ollama') {
    cloudSummary.push(`${providerLabels[brainProvider]} (synthesis)`)
  }
  const bytes = textEncoder.encode(task).length
  const requirements = requirementText.split(/\r?\n/).map((line) => line.trim()).filter(Boolean)
  const preparing = requirements.length > 0
  const validRequirements = requirements.length <= 32 && requirements.every((text) => textEncoder.encode(text).length <= 500)
  const valid = task.trim().length > 0 && bytes <= taskLimit && model !== '' && validRequirements

  useEffect(() => {
    active.current = true
    return () => { active.current = false }
  }, [])

  function updateMember(id: CloudProviderId, patch: Partial<MemberDraft>) {
    setMembers((previous) => ({ ...previous, [id]: { ...previous[id], ...patch } }))
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!valid || submitting) return
    const data = new FormData(event.currentTarget)
    const snapshot = data.get('context_snapshot_id')
    setError('')
    const body = preparing ? { task, model, requirements } : {
      task, model, context, mode: usesCloud ? 'hybrid' : 'local', template: data.get('template'),
      ...(snapshot ? { context_snapshot_id: Number(snapshot) } : {}),
      ...(customRouting ? {
        main_brain: {
          provider: brainProvider,
          model: resolvedBrainModel || model,
          ...(brainProvider === 'codex' && brainEffort ? { reasoning_effort: brainEffort } : {}),
        },
        ...(activeMembers.length > 0 ? { council_members: activeMembers } : {}),
      } : {}),
      ...(allowFallback ? { allow_smaller_fallback: true } : {}),
    }
    const message = await start(preparing ? '/api/sessions/prepare' : '/api/sessions', body)
    if (message) setError(message)
  }

  async function start(url: string, body: object) {
    setSubmitting(true)
    try {
      const response = await fetch(url, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      })
      if (!response.ok) {
        const problem = await response.json() as { detail?: unknown }
        return typeof problem.detail === 'string' ? problem.detail : 'The session could not be started.'
      }
      const result = await response.json() as { id: string }
      if (active.current && window.location.hash === '#new') onStarted(result.id)
    } catch {
      return 'The start response was lost. Refresh session history before trying again.'
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <div className="new-session">
      <header className="detail-heading">
        <p className="eyebrow">Deliberation Setup</p>
        <h2>New session</h2>
        <p className="model-line">Draft an implementation prompt or solve a problem with an installed Ollama model and optional authorized cloud reviewers.</p>
      </header>
      <form className="sheet run-form" onSubmit={(event) => void submit(event)}>
        <fieldset disabled={submitting}>
          <label htmlFor="task">Task</label>
          <textarea id="task" rows={6} required value={task} aria-describedby="task-size"
            aria-invalid={bytes > taskLimit || undefined} onChange={(event) => setTask(event.currentTarget.value)}
            placeholder="Describe the outcome and any constraints." />
          <p className="form-note mono-meta" id="task-size">{bytes.toLocaleString()} / 3,000 UTF-8 bytes</p>
          <label htmlFor="initial-requirements">Requirements to review (optional)</label>
          <textarea id="initial-requirements" rows={3} value={requirementText} aria-describedby="requirements-limit"
            aria-invalid={!validRequirements || undefined} onChange={(event) => setRequirementText(event.currentTarget.value)} />
          <p className="form-note" id="requirements-limit">Enter up to 32 requirements, one per line, with up to 500 UTF-8 bytes each.</p>
          <div className={preparing ? undefined : 'form-fields'}>
            <label htmlFor="model">Ollama model
              <select id="model" value={model} disabled={!models.length} onChange={(event) => setModel(event.currentTarget.value)}>
                {!models.length && <option value="">{inventory ? 'No model available' : 'Loading models…'}</option>}
                {models.map((name) => <option key={name}>{name}</option>)}
              </select>
            </label>
            {!preparing && <label htmlFor="context">Context
              <select id="context" value={context} onChange={(event) => setContext(Number(event.currentTarget.value))}>
                <option value={8192}>8,192 tokens</option>
                <option value={16384}>16,384 tokens</option>
              </select>
            </label>}
          </div>
          <div hidden={preparing}><WorkflowTemplateSelect /></div>
          {!preparing && <label htmlFor="mode">Execution mode
            <select id="mode" value={mode} onChange={(event) => setMode(event.currentTarget.value === 'hybrid' ? 'hybrid' : 'local')}>
              <option value="local">Local only</option>
              <option value="hybrid">Hybrid with Codex</option>
            </select>
          </label>}
          {!preparing && (
            <fieldset className="sub-fieldset" aria-labelledby="main-brain-legend">
              <legend id="main-brain-legend">Main brain &amp; paid council members</legend>
              <div className="form-fields">
                <label htmlFor="main-brain-provider">Main brain (synthesizer)
                  <select id="main-brain-provider" value={brainProvider} onChange={(event) => {
                    const next = event.currentTarget.value as ProviderId
                    setBrainProvider(next)
                    setBrainModel('')
                    setBrainEffort('')
                  }}>
                    <option value="ollama">Local Ollama</option>
                    {cloudProviders.map((provider) => (
                      <option key={provider.id} value={provider.id}>
                        {provider.display_name} ({statusLabels[provider.status] ?? provider.status})
                      </option>
                    ))}
                  </select>
                </label>
                <label htmlFor="main-brain-model">Main brain model
                  <select id="main-brain-model" value={resolvedBrainModel} disabled={!brainModels.length}
                    onChange={(event) => setBrainModel(event.currentTarget.value)}>
                    {brainModels.map((item) => <option key={item} value={item}>{item}</option>)}
                  </select>
                </label>
                {brainProvider === 'codex' && (
                  <label htmlFor="main-brain-effort">Reasoning effort
                    <select id="main-brain-effort" value={brainEffort}
                      onChange={(event) => setBrainEffort(event.currentTarget.value as '' | 'low' | 'medium' | 'high')}>
                      <option value="">Default</option>
                      <option value="low">Low</option>
                      <option value="medium">Medium</option>
                      <option value="high">High</option>
                    </select>
                  </label>
                )}
              </div>
              <p className="form-note">Optional: include subscription CLI models you already pay for as council members.</p>
              <div className="grid gap-2">
                {cloudProviders.map((provider) => {
                  const id = provider.id as CloudProviderId
                  const draft = members[id]
                  const statusText = statusLabels[provider.status] ?? provider.status
                  return (
                    <div key={id} className="member-row">
                      <label className="inline-check">
                        <input type="checkbox" checked={draft.enabled}
                          onChange={(event) => updateMember(id, { enabled: event.currentTarget.checked })} />
                        <span>Include {provider.display_name} in council</span>
                      </label>
                      <span className="status" data-status={provider.status === 'available' ? 'available' : 'pending'}>{statusText}</span>
                      {draft.enabled && (
                        <>
                          <label className="sr-only" htmlFor={`member-model-${id}`}>{provider.display_name} model</label>
                          <select id={`member-model-${id}`} value={provider.models.includes(draft.model) ? draft.model : (provider.default_model ?? provider.models[0])}
                            onChange={(event) => updateMember(id, { model: event.currentTarget.value })}>
                            {provider.models.map((item) => <option key={item} value={item}>{item}</option>)}
                          </select>
                          <label className="sr-only" htmlFor={`member-role-${id}`}>{provider.display_name} role</label>
                          <select id={`member-role-${id}`} value={draft.role}
                            onChange={(event) => updateMember(id, { role: event.currentTarget.value === 'reviewer' ? 'reviewer' : 'proposer' })}>
                            <option value="proposer">Independent proposer</option>
                            <option value="reviewer">Critical reviewer</option>
                          </select>
                        </>
                      )}
                    </div>
                  )
                })}
              </div>
              {cloudSummary.length > 0 && (
                <p className="coverage-note" role="status">
                  {cloudSummary.length} cloud {cloudSummary.length === 1 ? 'call' : 'calls'}: {cloudSummary.join(', ')}. Each request requires preview and approval before sending.
                </p>
              )}
            </fieldset>
          )}
          {!preparing && <label className="inline-check">
            <input type="checkbox" checked={allowFallback}
              onChange={(event) => setAllowFallback(event.currentTarget.checked)} />
            <span>Allow fallback to a smaller local model on memory limit (keeps full context)</span>
          </label>}
          {!preparing && <ContextPicker />}
          {!preparing && !customRouting && mode === 'hybrid' && (
            <p className="form-note">Uses the installed Codex CLI with ChatGPT sign-in. Review and approve each of up to two requests before it is sent.</p>
          )}
          {inventory && !models.length && (
            <div className="form-message">
              <p>{'error' in inventory ? 'Start Ollama to load installed models.' : 'Install a model in Ollama, then reload the list.'}</p>
              <button type="button" className="button quiet" onClick={() => setReload((count) => count + 1)}>Reload models</button>
            </div>
          )}
          {error && <p className="coverage-note stale" data-severity="err" role="alert">{error}</p>}
          <button type="submit" className="button" disabled={!valid || submitting}>
            {preparing ? (submitting ? 'Saving draft…' : 'Prepare requirements')
              : (submitting ? 'Starting…' : (usesCloud ? 'Start hybrid council' : 'Start local council'))}
          </button>
        </fieldset>
      </form>
      <WorkflowPresetPreview taskLimit={taskLimit} submitting={submitting} cloudProviders={cloudProviders}
        onStart={(preset, task, context, mainBrain) => start('/api/sessions/preset', {
          preset, task, context, ...(mainBrain ? { main_brain: mainBrain } : {}),
        })} />
    </div>
  )
}
