import { useEffect, useState } from 'react'
import type { FormEvent } from 'react'
import type { CloudProviderId, ProvidersResponse } from './history'
import { providerLabels } from './history'
import { HashBadge } from './components/HashBadge'

type ArmMeta = {
  arm: 'A' | 'B' | 'C' | 'D' | 'E'
  label: string
  requires_cloud: boolean
}

type FixtureMeta = {
  id: string
  rubric: string[]
  expected_ids_count: number
  supports_distractors: boolean
}

type HardwareBaseline = {
  model: string
  context: number
  peak_vram_bytes: number
  peak_ram_bytes: number
  placement: string
  source: string
}

type SuiteSummary = {
  version: string
  locales: ('en' | 'sk')[]
  arms: ArmMeta[]
  fixtures: FixtureMeta[]
  hardware_baselines: HardwareBaseline[]
  hardware_disclaimer: string
  scoring_limitation: string
}

type ComparisonSummary = {
  id: string
  fixture_id: string
  locale: 'en' | 'sk'
  local_model: string
  cloud_provider: CloudProviderId
  context: number
  revealed: boolean
  created_at: string
  completed_arms: number
  pending_cloud_arms: number
}

type ArmMatrixEntry = {
  arm: 'A' | 'B' | 'C' | 'D' | 'E'
  label: string
  requires_cloud: boolean
  status: string
  provenance: string
  limitations: string[]
}

type HumanScore = {
  clarity: number
  completeness: number
  accuracy: number
  notes: string
  preferred: boolean
  updated_at?: string
}

type ScoreDetail = {
  json_valid: boolean
  shape_valid: boolean
  matched_ids: string[]
  missing_ids: string[]
  unexpected_ids: string[]
  answer_matches: boolean | null
  deterministic_pass: boolean
}

type BlindedCandidate = {
  blind_label: string
  status: string
  output_text: string | null
  deterministic_pass: boolean | null
  human_score: HumanScore | null
  arm?: 'A' | 'B' | 'C' | 'D' | 'E'
  arm_label?: string
  model_label?: string | null
  elapsed_ms?: number | null
  local_calls?: number
  cloud_calls?: number
  provenance?: string
  score?: ScoreDetail | null
  limitations?: string[]
}

type ComparisonDetail = {
  id: string
  fixture_id: string
  locale: 'en' | 'sk'
  local_model: string
  cloud_provider: CloudProviderId
  context: number
  distractor_rows: number
  prompt_sha256: string
  revealed: boolean
  created_at: string
  rubric: string[]
  expected_ids_count: number
  arm_matrix: ArmMatrixEntry[]
  blinded_candidates: BlindedCandidate[]
}

function formatGiB(bytes: number) {
  return `${(bytes / 2 ** 30).toFixed(2)} GiB`
}

function statusBadgeValue(status: string) {
  if (status === 'completed') return 'complete'
  if (status === 'failed') return 'failed'
  if (status === 'pending_authorization') return 'partial'
  return status
}

function CandidateReviewForm({
  comparisonId,
  candidate,
  revealed,
  onSaved,
}: {
  comparisonId: string
  candidate: BlindedCandidate
  revealed: boolean
  onSaved: (updated: ComparisonDetail) => void
}) {
  const existing = candidate.human_score
  const [clarity, setClarity] = useState(existing?.clarity ?? 3)
  const [completeness, setCompleteness] = useState(existing?.completeness ?? 3)
  const [accuracy, setAccuracy] = useState(existing?.accuracy ?? 3)
  const [notes, setNotes] = useState(existing?.notes ?? '')
  const [preferred, setPreferred] = useState(existing?.preferred ?? false)
  const [saving, setSaving] = useState(false)
  const [feedback, setFeedback] = useState('')
  const [error, setError] = useState('')

  useEffect(() => {
    setClarity(candidate.human_score?.clarity ?? 3)
    setCompleteness(candidate.human_score?.completeness ?? 3)
    setAccuracy(candidate.human_score?.accuracy ?? 3)
    setNotes(candidate.human_score?.notes ?? '')
    setPreferred(candidate.human_score?.preferred ?? false)
  }, [candidate.human_score, candidate.blind_label])

  async function submit(event: FormEvent) {
    event.preventDefault()
    setSaving(true)
    setError('')
    setFeedback('')
    try {
      const response = await fetch(`/api/benchmarks/comparisons/${comparisonId}/human-scores`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          blind_label: candidate.blind_label,
          clarity,
          completeness,
          accuracy,
          notes,
          preferred,
        }),
      })
      const payload = await response.json()
      if (!response.ok) throw new Error(payload.detail ?? 'Could not save review.')
      onSaved(payload as ComparisonDetail)
      setFeedback(`Saved review for ${candidate.blind_label}.`)
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not save review.')
    } finally {
      setSaving(false)
    }
  }

  return (
    <article className="sheet benchmark-candidate" aria-label={candidate.blind_label}>
      <header className="section-heading">
        <div>
          <h4>
            {candidate.blind_label}
            {revealed && candidate.arm && candidate.arm_label
              ? ` — Arm ${candidate.arm}: ${candidate.arm_label}`
              : ''}
          </h4>
          {candidate.deterministic_pass !== null && (
            <span className="form-note">
              Deterministic check: {candidate.deterministic_pass ? 'Pass' : 'Fail'}
            </span>
          )}
        </div>
        <div className="session-actions">
          {candidate.human_score?.preferred && <span className="status" data-status="complete">Preferred</span>}
          <span className="status" data-status={statusBadgeValue(candidate.status)}>
            {candidate.status.replaceAll('_', ' ')}
          </span>
        </div>
      </header>

      <div className="live-body">
        {candidate.output_text !== null ? (
          <pre className="plain-text">{candidate.output_text}</pre>
        ) : (
          <p className="message">
            {candidate.status === 'pending_authorization'
              ? 'No output yet. Cloud execution requires explicit authorization.'
              : 'No output recorded yet.'}
          </p>
        )}

        {revealed && (
          <dl className="usage benchmark-metrics">
            <div><dt>Model</dt><dd>{candidate.model_label ?? 'Not run'}</dd></div>
            <div><dt>Elapsed</dt><dd>{candidate.elapsed_ms !== null && candidate.elapsed_ms !== undefined ? `${candidate.elapsed_ms.toFixed(1)} ms` : '—'}</dd></div>
            <div><dt>Calls</dt><dd>{`${candidate.local_calls ?? 0} local / ${candidate.cloud_calls ?? 0} cloud`}</dd></div>
            <div><dt>Provenance</dt><dd>{candidate.provenance ?? 'not_run'}</dd></div>
            {candidate.score && (
              <>
                <div><dt>Matched IDs</dt><dd>{candidate.score.matched_ids.length ? candidate.score.matched_ids.join(', ') : 'None'}</dd></div>
                <div><dt>Missing IDs</dt><dd>{candidate.score.missing_ids.length ? candidate.score.missing_ids.join(', ') : 'None'}</dd></div>
                <div><dt>Unexpected IDs</dt><dd>{candidate.score.unexpected_ids.length ? candidate.score.unexpected_ids.join(', ') : 'None'}</dd></div>
              </>
            )}
          </dl>
        )}

        {revealed && candidate.limitations && candidate.limitations.length > 0 && (
          <ul className="form-note benchmark-limitations">
            {candidate.limitations.map((note, idx) => <li key={idx}>{note}</li>)}
          </ul>
        )}

        <form className="benchmark-review-form" onSubmit={(event) => void submit(event)}>
          <div className="benchmark-scores-grid">
            <label>
              Clarity (1–5)
              <select value={clarity} onChange={(e) => setClarity(Number(e.target.value))}>
                {[1, 2, 3, 4, 5].map((value) => <option key={value} value={value}>{value}</option>)}
              </select>
            </label>
            <label>
              Completeness (1–5)
              <select value={completeness} onChange={(e) => setCompleteness(Number(e.target.value))}>
                {[1, 2, 3, 4, 5].map((value) => <option key={value} value={value}>{value}</option>)}
              </select>
            </label>
            <label>
              Accuracy (1–5)
              <select value={accuracy} onChange={(e) => setAccuracy(Number(e.target.value))}>
                {[1, 2, 3, 4, 5].map((value) => <option key={value} value={value}>{value}</option>)}
              </select>
            </label>
          </div>
          <label>
            Human evaluation notes
            <textarea
              rows={2}
              maxLength={1000}
              value={notes}
              onChange={(e) => setNotes(e.target.value)}
              placeholder="Record rubric observations, omissions, or prose quality notes."
            />
          </label>
          <div className="session-actions benchmark-review-actions">
            <label className="checkbox-inline">
              <input type="checkbox" checked={preferred} onChange={(e) => setPreferred(e.target.checked)} />
              Mark as preferred candidate
            </label>
            <button className="button" type="submit" disabled={saving}>
              {saving ? 'Saving…' : 'Save review'}
            </button>
          </div>
          {feedback && <p className="copy-feedback" role="status">{feedback}</p>}
          {error && <p className="coverage-note stale" role="alert">{error}</p>}
        </form>
      </div>
    </article>
  )
}

export function Benchmarking() {
  const [suite, setSuite] = useState<SuiteSummary>()
  const [comparisons, setComparisons] = useState<ComparisonSummary[]>([])
  const [localModels, setLocalModels] = useState<string[]>([])
  const [active, setActive] = useState<ComparisonDetail>()
  const [error, setError] = useState('')
  const [statusMessage, setStatusMessage] = useState('')
  const [busy, setBusy] = useState(false)

  const [fixtureId, setFixtureId] = useState('')
  const [locale, setLocale] = useState<'en' | 'sk'>('en')
  const [localModel, setLocalModel] = useState('')
  const [cloudProvider, setCloudProvider] = useState<CloudProviderId>('codex')
  const [context, setContext] = useState<8192 | 16384>(8192)
  const [distractorRows, setDistractorRows] = useState(0)

  const [importArm, setImportArm] = useState<'A' | 'B' | 'C' | 'D' | 'E'>('A')
  const [importModel, setImportModel] = useState('')
  const [importOutput, setImportOutput] = useState('')
  const [importElapsed, setImportElapsed] = useState('')
  const [importLocalCalls, setImportLocalCalls] = useState(0)
  const [importCloudCalls, setImportCloudCalls] = useState(1)

  async function refreshList() {
    const response = await fetch('/api/benchmarks/comparisons')
    if (response.ok) {
      const data: ComparisonSummary[] = await response.json()
      setComparisons(data)
    }
  }

  useEffect(() => {
    let cancelled = false
    async function load() {
      try {
        const [suiteRes, compRes, provRes] = await Promise.all([
          fetch('/api/benchmarks/suite'),
          fetch('/api/benchmarks/comparisons'),
          fetch('/api/providers'),
        ])
        if (!suiteRes.ok) throw new Error('Benchmark suite is unavailable.')
        const suiteData: SuiteSummary = await suiteRes.json()
        const compData: ComparisonSummary[] = compRes.ok ? await compRes.json() : []
        let models: string[] = []
        if (provRes.ok) {
          const provData: ProvidersResponse = await provRes.json()
          models = provData.local_models
        }
        if (cancelled) return
        setSuite(suiteData)
        setComparisons(compData)
        setLocalModels(models)
        if (suiteData.fixtures.length) setFixtureId((prev) => prev || suiteData.fixtures[0].id)
        if (models.length) setLocalModel((prev) => prev || models[0])
      } catch (err) {
        if (!cancelled) setError(err instanceof Error ? err.message : 'Benchmarking data is unavailable.')
      }
    }
    void load()
    return () => { cancelled = true }
  }, [])

  async function openComparison(id: string) {
    setError('')
    setStatusMessage('')
    try {
      const response = await fetch(`/api/benchmarks/comparisons/${id}`)
      const payload = await response.json()
      if (!response.ok) throw new Error(payload.detail ?? 'Could not load comparison.')
      setActive(payload as ComparisonDetail)
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not load comparison.')
    }
  }

  async function createComparison(event: FormEvent) {
    event.preventDefault()
    setBusy(true)
    setError('')
    setStatusMessage('')
    try {
      const response = await fetch('/api/benchmarks/comparisons', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          fixture_id: fixtureId,
          locale,
          local_model: localModel.trim(),
          cloud_provider: cloudProvider,
          context,
          distractor_rows: fixtureId === 'long-context' ? distractorRows : 0,
        }),
      })
      const payload = await response.json()
      if (!response.ok) throw new Error(payload.detail ?? 'Could not create comparison.')
      const created = payload as ComparisonDetail
      setActive(created)
      setStatusMessage(`Created A–E comparison for ${created.fixture_id} (${created.locale}).`)
      await refreshList()
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not create comparison.')
    } finally {
      setBusy(false)
    }
  }

  async function runLocalArm() {
    if (!active) return
    setBusy(true)
    setError('')
    setStatusMessage('')
    try {
      const response = await fetch(`/api/benchmarks/comparisons/${active.id}/run-local`, {
        method: 'POST',
      })
      const payload = await response.json()
      if (!response.ok) throw new Error(payload.detail ?? 'Local benchmark run failed.')
      setActive(payload as ComparisonDetail)
      setStatusMessage('Local-only arm (E) completed and scored deterministically.')
      await refreshList()
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Local benchmark run failed.')
    } finally {
      setBusy(false)
    }
  }

  async function revealIdentities() {
    if (!active) return
    setBusy(true)
    setError('')
    setStatusMessage('')
    try {
      const response = await fetch(`/api/benchmarks/comparisons/${active.id}/reveal`, {
        method: 'POST',
      })
      const payload = await response.json()
      if (!response.ok) throw new Error(payload.detail ?? 'Could not reveal identities.')
      setActive(payload as ComparisonDetail)
      setStatusMessage('Candidate identities and measured metrics are now revealed.')
      await refreshList()
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not reveal identities.')
    } finally {
      setBusy(false)
    }
  }

  async function recordExternalArm(event: FormEvent) {
    event.preventDefault()
    if (!active) return
    setBusy(true)
    setError('')
    setStatusMessage('')
    try {
      const elapsedValue = importElapsed.trim() ? Number(importElapsed) : null
      const response = await fetch(`/api/benchmarks/comparisons/${active.id}/record-arm`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          arm: importArm,
          output_text: importOutput,
          model_label: importModel.trim() || null,
          elapsed_ms: elapsedValue !== null && Number.isFinite(elapsedValue) ? elapsedValue : null,
          local_calls: importLocalCalls,
          cloud_calls: importCloudCalls,
        }),
      })
      const payload = await response.json()
      if (!response.ok) throw new Error(payload.detail ?? 'Could not record arm output.')
      setActive(payload as ComparisonDetail)
      setImportOutput('')
      setStatusMessage(`Recorded offline output for Arm ${importArm}.`)
      await refreshList()
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not record arm output.')
    } finally {
      setBusy(false)
    }
  }

  const selectedFixture = suite?.fixtures.find((item) => item.id === fixtureId)

  return (
    <section aria-labelledby="benchmarks-title">
      <header className="detail-heading">
        <div className="detail-meta">
          <span>Evaluation</span>
          <span className="meta-sep" aria-hidden="true">·</span>
          <span className="mono-meta">{suite ? suite.version : 'quality-v1'}</span>
        </div>
        <h2 id="benchmarks-title">Benchmarking</h2>
        <p className="model-line">
          Reproducible A–E comparisons with blinded output order, deterministic ID scoring, and human rubric review.
          Cloud arms remain pending authorization and never execute automatically.
        </p>
      </header>

      {error && <p className="coverage-note stale" data-severity="err" role="alert">{error}</p>}
      {statusMessage && <p className="run-progress" role="status">{statusMessage}</p>}

      <section className="sheet" aria-labelledby="new-comparison-title">
        <header className="section-heading">
          <h3 id="new-comparison-title">New A–E comparison</h3>
        </header>
        <form className="run-form" onSubmit={(event) => void createComparison(event)}>
          <fieldset disabled={busy || !suite}>
            <div className="form-fields">
              <label>
                Fixture
                <select value={fixtureId} onChange={(e) => setFixtureId(e.target.value)}>
                  {(suite?.fixtures ?? []).map((item) => (
                    <option key={item.id} value={item.id}>{item.id}</option>
                  ))}
                </select>
              </label>
              <label>
                Locale
                <select value={locale} onChange={(e) => setLocale(e.target.value as 'en' | 'sk')}>
                  <option value="en">English (en)</option>
                  <option value="sk">Slovak (sk)</option>
                </select>
              </label>
              <label>
                Local model (Arm E / local reviewer)
                {localModels.length > 0 ? (
                  <select value={localModel} onChange={(e) => setLocalModel(e.target.value)}>
                    {localModels.map((name) => <option key={name} value={name}>{name}</option>)}
                  </select>
                ) : (
                  <input
                    className="search"
                    value={localModel}
                    onChange={(e) => setLocalModel(e.target.value)}
                    placeholder="e.g. gemma4:12b"
                    required
                  />
                )}
              </label>
              <label>
                Cloud baseline provider (Arms A–D)
                <select value={cloudProvider} onChange={(e) => setCloudProvider(e.target.value as CloudProviderId)}>
                  {(['codex', 'claude', 'gemini', 'kimi'] as CloudProviderId[]).map((pid) => (
                    <option key={pid} value={pid}>{providerLabels[pid] ?? pid}</option>
                  ))}
                </select>
              </label>
              <label>
                Context window
                <select value={context} onChange={(e) => setContext(Number(e.target.value) as 8192 | 16384)}>
                  <option value={8192}>8,192 tokens</option>
                  <option value={16384}>16,384 tokens</option>
                </select>
              </label>
              {selectedFixture?.supports_distractors && (
                <label>
                  Archive distractor rows
                  <input
                    className="search"
                    type="number"
                    min={0}
                    max={4096}
                    value={distractorRows}
                    onChange={(e) => setDistractorRows(Math.max(0, Number(e.target.value) || 0))}
                  />
                </label>
              )}
            </div>
            <button className="button" type="submit" disabled={busy || !fixtureId || !localModel.trim()}>
              {busy ? 'Working…' : 'Create A–E comparison'}
            </button>
          </fieldset>
        </form>
      </section>

      {comparisons.length > 0 && (
        <section className="sheet" aria-labelledby="saved-comparisons-title">
          <header className="section-heading">
            <h3 id="saved-comparisons-title">Saved comparisons</h3>
          </header>
          <ul className="assessment-list">
            {comparisons.map((item) => (
              <li key={item.id}>
                <header>
                  <strong>{item.fixture_id} · {item.locale.toUpperCase()} · {item.local_model}</strong>
                  <div className="session-actions">
                    <span className="status" data-status={item.revealed ? 'complete' : 'pending'}>
                      {item.revealed ? 'revealed' : 'blinded'}
                    </span>
                    <button className="button quiet" type="button" onClick={() => void openComparison(item.id)}>
                      Open
                    </button>
                  </div>
                </header>
                <p className="form-note">
                  {item.completed_arms}/5 completed · {item.pending_cloud_arms} cloud pending authorization · {item.context} ctx · {providerLabels[item.cloud_provider] ?? item.cloud_provider}
                </p>
              </li>
            ))}
          </ul>
        </section>
      )}

      {active && (
        <section className="sheet" aria-labelledby="active-comparison-title">
          <header className="section-heading">
            <div>
              <h3 id="active-comparison-title">
                Active comparison · {active.fixture_id} ({active.locale.toUpperCase()})
              </h3>
              <p className="form-note">
                <HashBadge value={active.prompt_sha256} prefix="Prompt SHA-256:" length={16} /> · {active.context.toLocaleString()} tokens
              </p>
            </div>
            <div className="session-actions">
              <button className="button" type="button" disabled={busy} onClick={() => void runLocalArm()}>
                Run local-only arm (E)
              </button>
              {!active.revealed ? (
                <button className="button quiet" type="button" disabled={busy} onClick={() => void revealIdentities()}>
                  Reveal models & metrics
                </button>
              ) : (
                <span className="status" data-status="complete">Identities revealed</span>
              )}
            </div>
          </header>

          <div className="live-body">
            <h4>Arm status matrix (A–E)</h4>
            <p className="form-note">
              Cloud arms A–D are visibly marked pending authorization until explicitly authorized or recorded offline.
            </p>
            <div className="table-scroll">
              <table className="benchmark-table">
                <thead>
                  <tr>
                    <th>Arm</th>
                    <th>Configuration</th>
                    <th>Status</th>
                    <th>Provenance</th>
                  </tr>
                </thead>
                <tbody>
                  {active.arm_matrix.map((row) => (
                    <tr key={row.arm}>
                      <td><strong>{row.arm}</strong></td>
                      <td>{row.label}</td>
                      <td>
                        <span className="status" data-status={statusBadgeValue(row.status)}>
                          {row.status.replaceAll('_', ' ')}
                        </span>
                      </td>
                      <td>{row.provenance.replaceAll('_', ' ')}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>

            <details className="sheet preset-preview">
              <summary>Record external arm output (offline evaluation)</summary>
              <form className="run-form" onSubmit={(event) => void recordExternalArm(event)}>
                <div className="form-fields">
                  <label>
                    Arm
                    <select value={importArm} onChange={(e) => setImportArm(e.target.value as 'A' | 'B' | 'C' | 'D' | 'E')}>
                      {(['A', 'B', 'C', 'D', 'E'] as const).map((arm) => <option key={arm} value={arm}>Arm {arm}</option>)}
                    </select>
                  </label>
                  <label>
                    Model label (hidden while blinded)
                    <input
                      className="search"
                      value={importModel}
                      onChange={(e) => setImportModel(e.target.value)}
                      placeholder="e.g. codex-gpt-6.2-sol"
                    />
                  </label>
                  <label>
                    Elapsed ms (optional)
                    <input
                      className="search"
                      type="number"
                      min={0}
                      value={importElapsed}
                      onChange={(e) => setImportElapsed(e.target.value)}
                    />
                  </label>
                  <label>
                    Local / Cloud calls
                    <div className="session-actions">
                      <input
                        className="search"
                        type="number"
                        min={0}
                        max={100}
                        aria-label="Local calls"
                        value={importLocalCalls}
                        onChange={(e) => setImportLocalCalls(Math.max(0, Number(e.target.value) || 0))}
                      />
                      <input
                        className="search"
                        type="number"
                        min={0}
                        max={100}
                        aria-label="Cloud calls"
                        value={importCloudCalls}
                        onChange={(e) => setImportCloudCalls(Math.max(0, Number(e.target.value) || 0))}
                      />
                    </div>
                  </label>
                </div>
                <label>
                  Output JSON / text
                  <textarea
                    rows={4}
                    value={importOutput}
                    onChange={(e) => setImportOutput(e.target.value)}
                    required
                    placeholder='{"ids": [...], "answer": "..."}'
                  />
                </label>
                <button className="button" type="submit" disabled={busy || !importOutput.trim()}>
                  Record arm output
                </button>
              </form>
            </details>

            <div className="benchmark-blind-panel">
              <h4>{active.revealed ? 'Evaluated candidates (revealed)' : 'Blinded review'}</h4>
              {active.rubric.length > 0 && (
                <div className="benchmark-rubric">
                  <strong>Rubric criteria</strong>
                  <ul>
                    {active.rubric.map((criterion, idx) => <li key={idx}>{criterion}</li>)}
                  </ul>
                </div>
              )}
              {suite?.scoring_limitation && <p className="form-note">{suite.scoring_limitation}</p>}

              {active.blinded_candidates.map((candidate) => (
                <CandidateReviewForm
                  key={`${active.id}-${candidate.blind_label}`}
                  comparisonId={active.id}
                  candidate={candidate}
                  revealed={active.revealed}
                  onSaved={(updated) => setActive(updated)}
                />
              ))}
            </div>
          </div>
        </section>
      )}

      {suite && suite.hardware_baselines.length > 0 && (
        <section className="sheet" aria-labelledby="hardware-baselines-title">
          <header className="section-heading">
            <h3 id="hardware-baselines-title">Measured RX 9070 XT hardware baselines</h3>
          </header>
          <div className="live-body">
            <p className="form-note">{suite.hardware_disclaimer}</p>
            <div className="table-scroll">
              <table className="benchmark-table">
                <thead>
                  <tr>
                    <th>Model</th>
                    <th>Context</th>
                    <th>Peak VRAM</th>
                    <th>Peak RAM</th>
                    <th>Placement</th>
                    <th>Source</th>
                  </tr>
                </thead>
                <tbody>
                  {suite.hardware_baselines.map((row) => (
                    <tr key={`${row.model}-${row.context}`}>
                      <td><code>{row.model}</code></td>
                      <td>{row.context.toLocaleString()}</td>
                      <td>{formatGiB(row.peak_vram_bytes)}</td>
                      <td>{formatGiB(row.peak_ram_bytes)}</td>
                      <td>{row.placement.replaceAll('_', ' ')}</td>
                      <td>{row.source}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        </section>
      )}
    </section>
  )
}
