import { useEffect, useState } from 'react'
import type { FormEvent } from 'react'
import { HashBadge } from './components/HashBadge'

const endpoint = '/api/model-manager'

type InstalledModel = {
  name: string
  disk_bytes: number | null
  digest: string | null
  family: string | null
  parameters: string | null
  quantization: string | null
  resident_vram_bytes: number | null
  resident_context: number | null
  capacity_8k?: { status: string; measurement_basis: string; warnings: string[] }
}
type CapacityReport = {
  model: string
  context: number
  status: string
  measurement_basis: string
  required_vram_bytes: number | null
  required_ram_bytes: number | null
  warnings: string[]
  uncertainty_note: string
  fallback_candidates: string[]
}
type Inventory = {
  models: InstalledModel[]
  providers: {
    id: string
    status: string
    version: string | null
    display_name?: string
    models?: string[]
  }[]
  downloadable: { name: string; download_bytes_estimate: number }[]
  disk_free_bytes: number | null
  hardware: {
    system: string | null
    architecture: string | null
    cpu: string | null
    logical_processors: number | null
    ram_bytes: number | null
    available_ram_bytes?: number | null
    display_adapters: { name: string; driver: string | null; dedicated_vram_bytes: number | null }[]
  }
}
type Settings = { context: number; temperature: number; top_p: number; seed: number | null; keep_alive: number }
type Details = {
  settings: Settings
  capabilities: {
    streaming_text: boolean
    structured_output: boolean
    cooperative_stream_cancellation: boolean
    context_limit: number | null
  }
}
type Confirmation = {
  token: string
  action: 'pull' | 'remove' | 'unload'
  model: string
  digest: string | null
  download_bytes_estimate: number | null
  expires_in_seconds: number
}
type Smoke = { passed: boolean; elapsed_seconds: number; usage: Record<string, number | undefined> }

const changeLabels = {
  pull: { title: 'Confirm download', button: 'Download model', busy: 'Downloading model…', done: 'downloaded.' },
  remove: { title: 'Confirm removal', button: 'Remove model', busy: 'Removing model…', done: 'removed.' },
  unload: {
    title: 'Confirm unload', button: 'Unload model', busy: 'Unloading model…',
    done: 'unloaded from memory. It is still installed.',
  },
} satisfies Record<Confirmation['action'], { title: string; button: string; busy: string; done: string }>

const labels: Record<string, string> = {
  ollama: 'Ollama',
  codex: 'Codex CLI',
  claude: 'Claude Code CLI',
  gemini: 'Gemini CLI',
  kimi: 'Kimi CLI',
  available: 'Available',
  provider_unavailable: 'Unavailable',
  provider_authentication: 'Sign-in required',
  unsupported_capability: 'Unsupported version or capability',
  provider_timeout: 'Connection timed out',
}
const capacityLabels: Record<string, string> = {
  fits: 'Fits GPU',
  tight: 'Tight headroom',
  gpu_cpu_offload: 'GPU + CPU offload',
  exceeds_capacity: 'Exceeds capacity',
  unknown: 'Unknown',
}
const basisLabels: Record<string, string> = {
  measured_rx9070xt_baseline: 'Measured RX 9070 XT baseline',
  estimated_from_disk_size: 'Estimated from disk size',
  unknown: 'Unknown footprint',
}
const decimal = new Intl.NumberFormat(undefined, { maximumFractionDigits: 2 })
const size = (value: number | null) => value === null ? 'Unknown' : `${decimal.format(value / 2 ** 30)} GiB`

async function request<T>(path = '', options?: RequestInit): Promise<T> {
  const response = await fetch(endpoint + path, options)
  const contentType = response.headers.get('content-type') ?? ''
  const isJson = contentType.includes('application/json')
  const data = isJson ? await response.json().catch(() => null) as { detail?: unknown } | null : null
  if (!response.ok) {
    throw new Error(typeof data?.detail === 'string' ? data.detail : 'The model request failed.')
  }
  if (!data) {
    throw new Error('The model request returned an invalid response.')
  }
  return data as T
}

function jsonBody(value: unknown, method = 'POST'): RequestInit {
  return { method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(value) }
}

function errorText(reason: unknown) {
  return reason instanceof Error ? reason.message : 'The model request failed.'
}

function ModelProfile({ model, disabled }: { model: InstalledModel; disabled: boolean }) {
  const [detail, setDetail] = useState<Details | null>(null)
  const [capacity, setCapacity] = useState<CapacityReport | null>(null)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [busy, setBusy] = useState('')
  const [result, setResult] = useState<Smoke | null>(null)
  const [reload, setReload] = useState(0)

  useEffect(() => {
    const controller = new AbortController()
    request<Details>(`/details?model=${encodeURIComponent(model.name)}`, { signal: controller.signal }).then(
      setDetail,
      (reason: unknown) => { if (!controller.signal.aborted) setError(errorText(reason)) },
    )
    return () => controller.abort()
  }, [model.name, reload])

  const selectedContext = detail?.settings.context
  useEffect(() => {
    if (selectedContext === undefined) return
    const controller = new AbortController()
    request<CapacityReport>(
      `/capacity?model=${encodeURIComponent(model.name)}&context=${selectedContext}`,
      { signal: controller.signal },
    ).then(
      setCapacity,
      () => { if (!controller.signal.aborted) setCapacity(null) },
    )
    return () => controller.abort()
  }, [model.name, selectedContext])

  function editSetting<K extends keyof Settings>(name: K, value: Settings[K]) {
    setDetail((previous) => previous ? { ...previous, settings: { ...previous.settings, [name]: value } } : previous)
    setNotice('')
  }

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!detail) return
    setBusy('Saving settings…')
    setError('')
    try {
      const settings = await request<Settings>('/settings', jsonBody({ model: model.name, ...detail.settings }, 'PUT'))
      setDetail({ ...detail, settings })
      setNotice('Smoke-test settings saved.')
    } catch (reason) {
      setError(errorText(reason))
    } finally {
      setBusy('')
    }
  }

  async function runSmoke() {
    setBusy('Running local smoke test…')
    setError('')
    setNotice('')
    setResult(null)
    try {
      setResult(await request<Smoke>('/smoke', jsonBody({ model: model.name })))
    } catch (reason) {
      setError(errorText(reason))
    } finally {
      setBusy('')
    }
  }

  return (
    <div className="sheet-body">
      {detail ? (
        <form className="run-form" onSubmit={(event) => void save(event)}>
          <fieldset disabled={disabled || busy !== ''}>
            <legend>Smoke-test settings</legend>
            <p className="form-note">
              Weight footprint estimate {size(model.disk_bytes)} from installed files. Memory use depends on context and runtime.
            </p>
            <p className="form-note">
              {detail.capabilities.streaming_text ? 'Text streaming. ' : ''}
              {detail.capabilities.structured_output ? 'JSON Schema output. ' : ''}
              Model context limit {detail.capabilities.context_limit?.toLocaleString() ?? 'unknown'}.
            </p>
            {capacity && (
              <div className="capacity-banner" aria-label="Memory capacity assessment">
                <strong>Capacity ({capacity.context.toLocaleString()} tokens): {capacityLabels[capacity.status] ?? capacity.status}</strong>
                <span>{basisLabels[capacity.measurement_basis] ?? capacity.measurement_basis}
                  {capacity.required_vram_bytes !== null && ` · VRAM ~${size(capacity.required_vram_bytes)}`}
                  {capacity.required_ram_bytes !== null && ` · RAM ~${size(capacity.required_ram_bytes)}`}</span>
                {capacity.warnings.map((warning, idx) => <span key={idx}>{warning}</span>)}
                <span>{capacity.uncertainty_note}</span>
                {capacity.fallback_candidates.length > 0 && (
                  <span>Smaller fallback candidates: {capacity.fallback_candidates.join(', ')}</span>
                )}
              </div>
            )}
            <div className="form-fields">
              <label>Smoke-test context
                <select value={detail.settings.context} onChange={(event) => editSetting('context', Number(event.target.value))}>
                  {[8192, 16384].map((context) => (
                    <option key={context} value={context} disabled={
                      detail.capabilities.context_limit !== null && context > detail.capabilities.context_limit
                    }>{context.toLocaleString()} tokens</option>
                  ))}
                </select>
              </label>
              <label>Temperature
                <input type="number" min="0" max="2" step="any" required value={detail.settings.temperature}
                  onChange={(event) => editSetting('temperature', Number(event.target.value))} />
              </label>
              <label>Top-p
                <input type="number" min="0" max="1" step="any" required value={detail.settings.top_p}
                  onChange={(event) => editSetting('top_p', Number(event.target.value))} />
              </label>
              <label>Seed
                <input type="number" min="0" max={2 ** 31 - 1} step="1" value={detail.settings.seed ?? ''}
                  onChange={(event) => editSetting('seed', event.target.value === '' ? null : Number(event.target.value))} />
              </label>
              <label>Keep-alive in seconds
                <input type="number" min="0" max="3600" step="1" required value={detail.settings.keep_alive}
                  onChange={(event) => editSetting('keep_alive', Number(event.target.value))} />
              </label>
            </div>
            <div className="export-actions">
              <button type="submit" className="button">Save smoke-test settings</button>
              <button type="button" className="button quiet" onClick={() => void runSmoke()}>Test saved settings</button>
            </div>
          </fieldset>
        </form>
      ) : !error && <p role="status">Reading model capabilities…</p>}
      {busy && <p role="status">{busy}</p>}
      {notice && <p role="status">{notice}</p>}
      {error && <p role="alert">{error}</p>}
      {!detail && error && <button className="button quiet" type="button" onClick={() => {
        setError('')
        setReload((count) => count + 1)
      }}>Retry capabilities</button>}
      {result && <p role="status">
        {result.passed ? 'Smoke test passed' : 'Smoke test returned an unexpected answer'}.
        {' '}{decimal.format(result.elapsed_seconds)} s.
        {' '}Input tokens {result.usage.input_tokens ?? 'unknown'}, output tokens {result.usage.output_tokens ?? 'unknown'}.
      </p>}
    </div>
  )
}

export function ModelManager() {
  const [inventory, setInventory] = useState<Inventory | null>(null)
  const [reload, setReload] = useState(0)
  const [selected, setSelected] = useState('')
  const [download, setDownload] = useState('')
  const [confirmation, setConfirmation] = useState<Confirmation | null>(null)
  const [busy, setBusy] = useState('')
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')

  useEffect(() => {
    const controller = new AbortController()
    request<Inventory>('', { signal: controller.signal }).then(
      setInventory,
      (reason: unknown) => { if (!controller.signal.aborted) setError(errorText(reason)) },
    )
    return () => controller.abort()
  }, [reload])

  const model = inventory?.models.find((row) => row.name === selected) ?? inventory?.models[0]
  const candidate = inventory?.downloadable.find((row) => row.name === download) ?? inventory?.downloadable[0]

  async function prepare(action: Confirmation['action'], modelName: string) {
    setError('')
    setNotice('')
    setBusy('Preparing confirmation…')
    try {
      setConfirmation(await request<Confirmation>('/prepare-change', jsonBody({ action, model: modelName })))
    } catch (reason) {
      setError(errorText(reason))
    } finally {
      setBusy('')
    }
  }

  async function confirm(plan: Confirmation) {
    const change = changeLabels[plan.action]
    setError('')
    setBusy(change.busy)
    try {
      await request('/confirm-change', jsonBody({ token: plan.token }))
      setNotice(`${plan.model} ${change.done}`)
      if (plan.action === 'unload') {
        setInventory((previous) => previous && {
          ...previous,
          models: previous.models.map((row) => row.name === plan.model
            ? { ...row, resident_context: null, resident_vram_bytes: null }
            : row),
        })
      }
    } catch (reason) {
      setError(errorText(reason))
    } finally {
      setConfirmation(null)
      setBusy('')
      setReload((count) => count + 1)
    }
  }

  const controlsDisabled = busy !== '' || confirmation !== null

  return (
    <div>
      <header className="detail-heading">
        <p className="eyebrow">Inference Inventory</p>
        <h2 id="model-manager-title">Model Manager</h2>
        <p className="model-line">Local Ollama inventory, provider CLI availability, memory capacity estimates, and smoke-test controls.</p>
      </header>
      <section className="sheet" aria-labelledby="model-inventory-title">
        <header className="section-heading">
          <h3 id="model-inventory-title">Installed models &amp; providers</h3>
          <button type="button" className="button quiet" disabled={controlsDisabled} onClick={() => {
            setError('')
            setReload((count) => count + 1)
          }}>Refresh inventory</button>
        </header>
        {!inventory && !error && <p className="sheet-body message" role="status">Discovering models and providers…</p>}
        {error && <p className="coverage-note" data-severity="err" role="alert">{error}</p>}
        {notice && <p className="run-progress" role="status">{notice}</p>}
        {busy && <p className="sheet-body message" role="status">{busy}</p>}
        {inventory && (
          <div className="sheet-body">
            <ul className="provider-grid" aria-label="Provider status">
              {inventory.providers.map((provider) => (
                <li key={provider.id} className="provider-card">
                  <div className="provider-card-top">
                    <strong>{labels[provider.id] ?? provider.display_name ?? provider.id}</strong>
                    <span className="status" data-status={provider.status === 'available' ? 'available' : 'partial'}>
                      {labels[provider.status] ?? 'Check connection'}
                    </span>
                  </div>
                  {provider.version && <span className="form-note mono-meta">{provider.version}</span>}
                  {provider.models && provider.models.length > 0 && (
                    <small className="form-note mono-meta">Models: {provider.models.join(', ')}</small>
                  )}
                </li>
              ))}
            </ul>
            <div className="table-scroll">
              {inventory.models.length ? (
                <table className="data-table">
                  <thead><tr>
                    <th scope="col">Installed model</th><th scope="col">Quantization</th>
                    <th scope="col">On disk</th><th scope="col">Ollama resident VRAM</th>
                    <th scope="col">Capacity (8K)</th>
                  </tr></thead>
                  <tbody>{inventory.models.map((row) => <tr key={row.name}>
                    <th scope="row">{row.name}{row.parameters && <small className="block form-note">{row.parameters}</small>}</th>
                    <td className="mono-meta">{row.quantization ?? 'Unknown'}</td>
                    <td className="mono-meta">{size(row.disk_bytes)}</td>
                    <td className="mono-meta">{size(row.resident_vram_bytes)}</td>
                    <td>
                      {row.capacity_8k ? (
                        <span className="status" data-status={row.capacity_8k.status}>
                          {capacityLabels[row.capacity_8k.status] ?? row.capacity_8k.status}
                        </span>
                      ) : 'Unknown'}
                    </td>
                  </tr>)}</tbody>
                </table>
              ) : <p className="message">No installed local models were discovered.</p>}
            </div>
            {candidate && <div className="export-actions">
              <label>Reviewed local download{' '}
                <select value={candidate.name} disabled={controlsDisabled} onChange={(event) => setDownload(event.target.value)}>
                  {inventory.downloadable.map((row) => <option key={row.name} value={row.name}>
                    {row.name} · about {size(row.download_bytes_estimate)}
                  </option>)}
                </select>
              </label>
              <button type="button" className="button quiet" disabled={controlsDisabled}
                onClick={() => void prepare('pull', candidate.name)}>Review download</button>
              <span className="form-note mono-meta">Model storage free {size(inventory.disk_free_bytes)}</span>
            </div>}
          </div>
        )}
      </section>
      {confirmation && <section className="sheet confirm-sheet" aria-labelledby="model-confirmation-title">
        <header className="section-heading">
          <h3 id="model-confirmation-title">{changeLabels[confirmation.action].title}</h3>
          <span className="status" data-status="partial">Expires in {confirmation.expires_in_seconds}s</span>
        </header>
        <div className="sheet-body">
          <p>Model <strong className="mono-meta">{confirmation.model}</strong></p>
          {confirmation.download_bytes_estimate !== null && <p>Estimated download {size(confirmation.download_bytes_estimate)}.</p>}
          {confirmation.digest && (
            <p className="break-all">
              Installed digest {confirmation.digest} <HashBadge value={confirmation.digest} length={8} />
            </p>
          )}
          {confirmation.action === 'unload' && (
            <p className="message">The model stays installed on disk. A later request to Ollama can load it into memory again.</p>
          )}
          <p className="form-note">Confirmation is valid for {confirmation.expires_in_seconds} seconds.</p>
          <div className="export-actions">
            <button type="button" className="button" disabled={busy !== ''}
              onClick={() => void confirm(confirmation)}>
              {changeLabels[confirmation.action].button}
            </button>
            <button type="button" className="button quiet" disabled={busy !== ''}
              onClick={() => setConfirmation(null)}>Cancel confirmation</button>
          </div>
        </div>
      </section>}
      {inventory && model && <section className="sheet" aria-labelledby="model-settings-title">
        <header className="section-heading">
          <h3 id="model-settings-title">Model settings</h3>
          <div className="export-actions">
            <label>Installed model{' '}
              <select value={model.name} onChange={(event) => setSelected(event.target.value)} disabled={controlsDisabled}>
                {inventory.models.map((row) => <option key={row.name}>{row.name}</option>)}
              </select>
            </label>
            {(model.resident_context !== null || model.resident_vram_bytes !== null) && (
              <button type="button" className="button quiet" disabled={controlsDisabled || model.digest === null}
                onClick={() => void prepare('unload', model.name)}>Review unload</button>
            )}
            <button type="button" className="button danger" disabled={controlsDisabled || model.digest === null}
              onClick={() => void prepare('remove', model.name)}>Review removal</button>
          </div>
        </header>
        <ModelProfile key={model.name} model={model} disabled={controlsDisabled} />
      </section>}
      {inventory && <section className="sheet" aria-labelledby="hardware-title">
        <header className="section-heading"><h3 id="hardware-title">Hardware diagnostics</h3></header>
        <div className="sheet-body">
          <dl className="usage">
            <div><dt>System</dt><dd>{inventory.hardware.system ?? 'Unknown system'} {inventory.hardware.architecture}</dd></div>
            <div><dt>CPU</dt><dd>{inventory.hardware.cpu ?? 'unknown'}</dd></div>
            <div><dt>Logical processors</dt><dd>{inventory.hardware.logical_processors ?? 'unknown'}</dd></div>
            <div><dt>System RAM</dt><dd>{size(inventory.hardware.ram_bytes)}</dd></div>
            <div><dt>Available RAM</dt><dd>{size(inventory.hardware.available_ram_bytes ?? null)}</dd></div>
          </dl>
          {inventory.hardware.display_adapters.length ? <ul className="assessment-list" aria-label="Display adapters">
            {inventory.hardware.display_adapters.map((adapter, index) => <li key={`${adapter.name}-${index}`}>
              {adapter.name} · Dedicated VRAM {size(adapter.dedicated_vram_bytes)}
              {adapter.driver ? ` · Driver ${adapter.driver}` : ''}
            </li>)}
          </ul> : <p className="message">Display adapters unknown.</p>}
        </div>
      </section>}
    </div>
  )
}
