import { useEffect, useState } from 'react'
import { providerLabels } from './history'

type ProviderDiagnostic = {
  id: string
  display_name?: string
  status: string
  version: string | null
  default_model?: string | null
  destination?: string
}

type DisplayAdapter = {
  name: string
  driver: string | null
  dedicated_vram_bytes: number | null
}

type HardwareDiagnostic = {
  system: string | null
  architecture: string | null
  cpu: string | null
  logical_processors: number | null
  ram_bytes: number | null
  available_ram_bytes: number | null
  display_adapters: DisplayAdapter[]
}

type DiagnosticsPayload = {
  app: {
    title: string
    schema_version: number
    database_name: string
    database_exists: boolean
    database_status: string
  }
  security: Record<string, boolean>
  providers: ProviderDiagnostic[]
  models: {
    installed_count: number
    resident: string[]
  }
  hardware: HardwareDiagnostic | null
  sessions: {
    total_recent: number
    active_runs: number
  }
  capabilities: {
    workflow_templates: string[]
    executable_presets: string[]
    cloud_providers: string[]
  }
}

const securityLabels: Record<string, string> = {
  loopback_only: 'Loopback-only binding (127.0.0.1)',
  same_origin_mutations: 'Same-origin enforcement on mutations',
  csp_enabled: 'Content-Security-Policy header active',
  api_keys_stripped: 'Cloud API key environment variables stripped',
  cloud_consent_required: 'Per-request explicit cloud authorization required',
  auto_execute_prompts: 'Automatic execution of generated prompts',
  secret_files_excluded: 'Secret files excluded from project context',
}

function formatGiB(bytes: number | null) {
  if (bytes === null || bytes <= 0) return 'Unknown'
  return `${(bytes / 2 ** 30).toFixed(2)} GiB`
}

export function Diagnostics() {
  const [data, setData] = useState<DiagnosticsPayload>()
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [revision, setRevision] = useState(0)

  useEffect(() => {
    let cancelled = false
    async function load() {
      setLoading(true)
      setError('')
      try {
        const response = await fetch('/api/diagnostics')
        if (!response.ok) throw new Error('Diagnostics are unavailable.')
        const payload: DiagnosticsPayload = await response.json()
        if (!cancelled) setData(payload)
      } catch (err) {
        if (!cancelled) setError(err instanceof Error ? err.message : 'Diagnostics are unavailable.')
      } finally {
        if (!cancelled) setLoading(false)
      }
    }
    void load()
    return () => { cancelled = true }
  }, [revision])

  return (
    <section aria-labelledby="diagnostics-title">
      <header className="detail-heading">
        <div className="detail-meta">
          <span>Settings &amp; Diagnostics</span>
          {data && (
            <>
              <span className="meta-sep" aria-hidden="true">·</span>
              <span className="mono-meta">Schema v{data.app.schema_version}</span>
            </>
          )}
        </div>
        <h2 id="diagnostics-title">Diagnostics</h2>
        <p className="model-line">
          Redacted runtime health, provider CLI discovery, security boundaries, workspace storage, and host hardware.
        </p>
        <div className="session-actions">
          <button className="button quiet" type="button" disabled={loading} onClick={() => setRevision((r) => r + 1)}>
            {loading ? 'Refreshing…' : 'Refresh diagnostics'}
          </button>
        </div>
      </header>

      {error && <p className="coverage-note stale" data-severity="err" role="alert">{error}</p>}
      {loading && !data && <p className="message" role="status">Loading diagnostics…</p>}

      {data && (
        <>
          <section className="sheet" aria-labelledby="security-posture-title">
            <header className="section-heading">
              <h3 id="security-posture-title">Security & privacy boundaries</h3>
            </header>
            <ul className="assessment-list">
              {Object.entries(data.security).map(([key, enabled]) => {
                const isSafe = key === 'auto_execute_prompts' ? !enabled : enabled
                return (
                  <li key={key}>
                    <header>
                      <strong>{securityLabels[key] ?? key.replaceAll('_', ' ')}</strong>
                      <span className="status" data-status={isSafe ? 'complete' : 'failed'}>
                        {enabled ? 'Enabled' : 'Disabled'}
                      </span>
                    </header>
                  </li>
                )
              })}
            </ul>
          </section>

          <section className="sheet" aria-labelledby="provider-health-title">
            <header className="section-heading">
              <h3 id="provider-health-title">Provider health & CLI discovery</h3>
            </header>
            <div className="table-scroll">
              <table className="benchmark-table">
                <thead>
                  <tr>
                    <th>Provider</th>
                    <th>Status</th>
                    <th>Version</th>
                    <th>Default model</th>
                  </tr>
                </thead>
                <tbody>
                  {data.providers.map((provider) => (
                    <tr key={provider.id}>
                      <td><strong>{provider.display_name ?? providerLabels[provider.id] ?? provider.id}</strong></td>
                      <td>
                        <span className="status" data-status={provider.status === 'available' ? 'complete' : 'partial'}>
                          {provider.status.replaceAll('_', ' ')}
                        </span>
                      </td>
                      <td>{provider.version ?? 'Not detected'}</td>
                      <td>{provider.default_model ? <code>{provider.default_model}</code> : 'Dynamic / local'}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </section>

          <section className="sheet" aria-labelledby="workspace-summary-title">
            <header className="section-heading">
              <h3 id="workspace-summary-title">Workspace & capabilities</h3>
            </header>
            <div className="live-body">
              <dl className="usage benchmark-metrics">
                <div><dt>Schema version</dt><dd>{data.app.schema_version}</dd></div>
                <div><dt>Database file</dt><dd><code>{data.app.database_name}</code></dd></div>
                <div><dt>Database status</dt><dd>{data.app.database_exists ? data.app.database_status : 'not initialized'}</dd></div>
                <div><dt>Recent sessions</dt><dd>{data.sessions.total_recent}</dd></div>
                <div><dt>Active runs</dt><dd>{data.sessions.active_runs}</dd></div>
                <div><dt>Installed local models</dt><dd>{data.models.installed_count}</dd></div>
                <div><dt>Resident models</dt><dd>{data.models.resident.length ? data.models.resident.join(', ') : 'None'}</dd></div>
                <div><dt>Workflow templates</dt><dd>{data.capabilities.workflow_templates.length}</dd></div>
                <div><dt>Executable presets</dt><dd>{data.capabilities.executable_presets.join(', ')}</dd></div>
              </dl>
            </div>
          </section>

          {data.hardware && (
            <section className="sheet" aria-labelledby="hardware-summary-title">
              <header className="section-heading">
                <h3 id="hardware-summary-title">Host hardware</h3>
              </header>
              <div className="live-body">
                <dl className="usage benchmark-metrics">
                  <div><dt>OS</dt><dd>{data.hardware.system ?? 'Unknown'} ({data.hardware.architecture ?? 'Unknown'})</dd></div>
                  <div><dt>CPU</dt><dd>{data.hardware.cpu ?? 'Unknown'}</dd></div>
                  <div><dt>Logical processors</dt><dd>{data.hardware.logical_processors ?? 'Unknown'}</dd></div>
                  <div><dt>Total RAM</dt><dd>{formatGiB(data.hardware.ram_bytes)}</dd></div>
                  <div><dt>Available RAM</dt><dd>{formatGiB(data.hardware.available_ram_bytes)}</dd></div>
                </dl>
                {data.hardware.display_adapters.length > 0 && (
                  <ul className="assessment-list">
                    {data.hardware.display_adapters.map((adapter, idx) => (
                      <li key={`${adapter.name}-${idx}`}>
                        <header>
                          <strong>{adapter.name}</strong>
                          <span className="form-note">VRAM: {formatGiB(adapter.dedicated_vram_bytes)}</span>
                        </header>
                        {adapter.driver && <p className="form-note">Driver: {adapter.driver}</p>}
                      </li>
                    ))}
                  </ul>
                )}
              </div>
            </section>
          )}
        </>
      )}
    </section>
  )
}
