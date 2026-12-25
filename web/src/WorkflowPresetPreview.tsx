import { useEffect, useRef, useState } from 'react'
import {
  executablePresetNames, providerLabels,
  type BrainSelection, type CloudProviderId, type ExecutablePreset, type ProviderId, type ProviderInfo,
} from './history'

const presets = [
  ['quick', 'Quick'],
  ['balanced', 'Balanced'],
  ['deep', 'Deep'],
  ['technical', 'Technical'],
  ['local_only', 'Local Only'],
] as const

const stageNames: Record<string, string> = {
  independent_proposals: 'Independent proposal',
  cross_examination: 'Cross-examination',
  rebuttal: 'Rebuttal',
  revision: 'Revision',
  synthesis: 'Synthesis',
  final_verification: 'Final verification',
}

type Plan = {
  stages: {
    id: string
    node: string
    round: number | null
    agent_slot: string
    provider: ProviderId
    model: string
    context_budget: number
    timeout: number
    max_retries: number
  }[]
  limits: { session_timeout: number }
  planned_local_calls: number
  planned_cloud_calls: number
}

type Preview =
  | { status: 'idle' | 'loading' }
  | { status: 'error'; message: string }
  | { status: 'ready'; plan: Plan; executable: boolean }

type PresetContext = 8192 | 16384

type Props = {
  taskLimit: number
  submitting: boolean
  cloudProviders?: ProviderInfo[]
  onStart: (
    preset: ExecutablePreset, task: string, context: PresetContext, mainBrain?: BrainSelection,
  ) => Promise<string | undefined>
}

export function WorkflowPresetPreview({ taskLimit, submitting, cloudProviders = [], onStart }: Props) {
  const [preset, setPreset] = useState('balanced')
  const [context, setContext] = useState<PresetContext>(8192)
  const [brainProvider, setBrainProvider] = useState<'' | CloudProviderId>('')
  const [brainModel, setBrainModel] = useState('')
  const [preview, setPreview] = useState<Preview>({ status: 'idle' })
  const pending = useRef<AbortController | null>(null)

  useEffect(() => () => pending.current?.abort(), [])

  const selectedProvider = cloudProviders.find((item) => item.id === brainProvider)
  const resolvedBrainModel = selectedProvider
    ? (selectedProvider.models.includes(brainModel) ? brainModel : (selectedProvider.default_model ?? selectedProvider.models[0]))
    : ''
  const selectedMainBrain: BrainSelection | undefined = (
    preset !== 'local_only' && brainProvider && resolvedBrainModel
      ? { provider: brainProvider, model: resolvedBrainModel }
      : undefined
  )

  async function loadPreview() {
    if (pending.current) return
    const request = new AbortController()
    pending.current = request
    setPreview({ status: 'loading' })
    try {
      const payload = {
        preset,
        ...(preset === 'local_only' ? { context } : {}),
        ...(selectedMainBrain ? { main_brain: selectedMainBrain } : {}),
      }
      const response = await fetch('/api/workflow-plans/preview', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
        signal: request.signal,
      })
      if (!response.ok) throw new Error('Workflow preview failed')
      const { plan, execution_available } = await response.json() as { plan: Plan; execution_available: boolean }
      if (!request.signal.aborted) setPreview({ status: 'ready', plan, executable: execution_available })
    } catch {
      if (!request.signal.aborted) {
        setPreview({ status: 'error', message: 'Could not load the workflow preview. Try again.' })
      }
    } finally {
      pending.current = null
    }
  }

  const loading = preview.status === 'loading'

  return (
    <details className="sheet preset-preview">
      <summary>Explore workflow presets</summary>
      <div className="run-form">
        <p className="message">Review the model assignments and limits before starting a preset.</p>
        <div className="preset-controls">
          <label>Workflow preset
            <select value={preset} disabled={loading || submitting} onChange={(event) => {
              setPreset(event.currentTarget.value)
              if (event.currentTarget.value === 'local_only') {
                setBrainProvider('')
                setBrainModel('')
              }
              setPreview({ status: 'idle' })
            }}>
              {presets.map(([value, name]) => <option key={value} value={value}>{name}</option>)}
            </select>
          </label>
          {preset !== 'local_only' && cloudProviders.length > 0 && (
            <label>Preset main brain
              <select value={brainProvider} disabled={loading || submitting} onChange={(event) => {
                setBrainProvider(event.currentTarget.value as '' | CloudProviderId)
                setBrainModel('')
                setPreview({ status: 'idle' })
              }}>
                <option value="">Default (Codex)</option>
                {cloudProviders.map((provider) => (
                  <option key={provider.id} value={provider.id}>{provider.display_name}</option>
                ))}
              </select>
            </label>
          )}
          {preset !== 'local_only' && selectedProvider && (
            <label>Preset main brain model
              <select value={resolvedBrainModel} disabled={loading || submitting} onChange={(event) => {
                setBrainModel(event.currentTarget.value)
                setPreview({ status: 'idle' })
              }}>
                {selectedProvider.models.map((item) => <option key={item} value={item}>{item}</option>)}
              </select>
            </label>
          )}
          {preset === 'local_only' && <label>Local Only context
            <select value={context} disabled={loading || submitting} onChange={(event) => {
              setContext(event.currentTarget.value === '16384' ? 16384 : 8192)
              setPreview({ status: 'idle' })
            }}>
              <option value={8192}>8,192 tokens</option>
              <option value={16384}>16,384 tokens</option>
            </select>
          </label>}
          <button type="button" className="button quiet" disabled={loading || submitting} onClick={() => void loadPreview()}>
            Preview preset
          </button>
        </div>
        {loading && <p className="message" role="status">Loading workflow preview…</p>}
        {preview.status === 'error' && <p className="message" role="alert">{preview.message}</p>}
        {preview.status === 'ready' && <>
          <PlanDetails plan={preview.plan} />
          {preview.executable && preset in executablePresetNames
            ? <StartPreset taskLimit={taskLimit} submitting={submitting} onStart={onStart}
                preset={preset as ExecutablePreset} context={preset === 'local_only' ? context : 8192}
                mainBrain={selectedMainBrain} />
            : <p className="message">This preset is available for preview.</p>}
        </>}
      </div>
    </details>
  )
}

function StartPreset({ taskLimit, submitting, onStart, context, preset, mainBrain }: Props & {
  context: PresetContext; preset: ExecutablePreset; mainBrain?: BrainSelection
}) {
  const [task, setTask] = useState('')
  const [error, setError] = useState('')
  const bytes = new TextEncoder().encode(task).length
  const valid = task.trim().length > 0 && bytes <= taskLimit

  return (
    <form className="preset-result" onSubmit={(event) => {
      event.preventDefault()
      if (!valid || submitting) return
      setError('')
      void onStart(preset, task, context, mainBrain).then((message) => setError(message ?? ''))
    }}>
      <fieldset disabled={submitting}>
        <label htmlFor="preset-task">Preset task</label>
        <textarea id="preset-task" rows={4} required value={task} aria-describedby="preset-task-size"
          aria-invalid={bytes > taskLimit || undefined} onChange={(event) => setTask(event.currentTarget.value)}
          placeholder="Describe the outcome and include any requirements for this run." />
        <p className="form-note" id="preset-task-size">
          {bytes.toLocaleString()} / {taskLimit.toLocaleString()} UTF-8 bytes
        </p>
        {preset === 'quick' && <p className="form-note">Review and approve the synthesis payload before Codex receives it.</p>}
        {preset !== 'local_only' && preset !== 'quick' && (
          <p className="form-note">Review and approve each cloud payload before it is sent.</p>
        )}
        {error && <p className="coverage-note stale" role="alert">{error}</p>}
        <button type="submit" className="button" disabled={!valid || submitting}>
          {submitting ? 'Starting…' : `Start ${executablePresetNames[preset]} preset`}
        </button>
      </fieldset>
    </form>
  )
}

function PlanDetails({ plan }: { plan: Plan }) {
  const cloudProviders = new Set(plan.stages.filter((stage) => stage.provider !== 'ollama').map((stage) => stage.provider))
  const onlyCodexOrNone = cloudProviders.size === 0 || (cloudProviders.size === 1 && cloudProviders.has('codex'))
  const cloudLabel = onlyCodexOrNone
    ? (plan.planned_cloud_calls === 1 ? 'Codex call' : 'Codex calls')
    : (plan.planned_cloud_calls === 1 ? 'cloud call' : 'cloud calls')
  return (
    <div className="preset-result">
      <p className="form-note" role="status">
        Up to {plan.planned_local_calls} local calls and {plan.planned_cloud_calls} {cloudLabel}.
        {' '}Session time limit {plan.limits.session_timeout.toLocaleString()} seconds.
      </p>
      <ol className="preset-stages" aria-label="Planned stages">
        {plan.stages.map((stage) => (
          <li key={stage.id}>
            <strong>{stageNames[stage.node] ?? stage.node}{stage.round !== null && ` · Round ${stage.round}`}</strong>
            <span className="form-note">
              {stage.agent_slot.replaceAll('-', ' ')} · {providerLabels[stage.provider] ?? stage.provider} · {stage.model}
            </span>
            <span className="form-note">
              {stage.context_budget.toLocaleString()} context tokens · {stage.timeout} s per attempt
              {stage.max_retries > 0 && ` · Up to ${stage.max_retries} retries`}
            </span>
          </li>
        ))}
      </ol>
    </div>
  )
}
