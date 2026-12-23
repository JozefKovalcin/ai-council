import { useEffect, useState } from 'react'

export const executablePresetNames = {
  local_only: 'Local Only',
  quick: 'Quick',
  balanced: 'Balanced',
  deep: 'Deep',
  technical: 'Technical',
  custom: 'Custom',
} as const
export type ExecutablePreset = keyof typeof executablePresetNames

export type WorkflowTemplate =
  | 'master_prompt'
  | 'problem_solving'
  | 'prompt_improvement'
  | 'architecture_design'
  | 'implementation_planning'
  | 'code_review'
  | 'research_analysis'

export const workflowTemplateLabels: Record<WorkflowTemplate, string> = {
  master_prompt: 'Master Prompt Engineering',
  problem_solving: 'General Problem Solving',
  prompt_improvement: 'Prompt Improvement',
  architecture_design: 'Architecture Design',
  implementation_planning: 'Implementation Planning',
  code_review: 'Code Review',
  research_analysis: 'Research and Analysis',
}

export const workflowOutputHeadings: Record<WorkflowTemplate, string> = {
  master_prompt: 'Final prompt',
  problem_solving: 'Final answer',
  prompt_improvement: 'Improved prompt',
  architecture_design: 'Architecture design',
  implementation_planning: 'Implementation plan',
  code_review: 'Code review report',
  research_analysis: 'Research analysis',
}

export type CloudProviderId = 'codex' | 'claude' | 'gemini' | 'kimi'
export type ProviderId = 'ollama' | CloudProviderId

export const providerLabels: Record<string, string> = {
  ollama: 'Ollama',
  codex: 'Codex',
  claude: 'Claude',
  gemini: 'Gemini',
  kimi: 'Kimi',
  system: 'Workflow',
}

export type ProviderInfo = {
  id: ProviderId
  display_name: string
  kind: 'local' | 'cloud'
  destination: string
  status: string
  version: string | null
  default_model: string | null
  models: string[]
  supports_reasoning_effort: boolean
}

export type ProvidersResponse = {
  local_models: string[]
  providers: ProviderInfo[]
}

export type BrainSelection = {
  provider: ProviderId
  model?: string | null
  reasoning_effort?: 'low' | 'medium' | 'high' | 'xhigh' | 'max' | 'ultra' | null
}

export type CouncilMemberConfig = {
  provider: CloudProviderId
  model?: string | null
  role: 'proposer' | 'reviewer'
  reasoning_effort?: 'low' | 'medium' | 'high' | 'xhigh' | 'max' | 'ultra' | null
}

export type CouncilConfig = {
  template: 'master_prompt' | 'problem_solving'
  main_brain: BrainSelection
  council_members: CouncilMemberConfig[]
}

export type Session = {
  id: string
  task: string
  mode: string
  status: string
  local_model: string | null
  codex_model: string | null
  created_at: string
  template: WorkflowTemplate
  preset: ExecutablePreset | null
  council_config?: CouncilConfig | null
}

export type Checkpoint = {
  stage: string
  text: string
  provider: string | null
  model: string | null
  seconds: number | null
  usage: Record<string, number> | null
  node: string | null
  agent_slot: string | null
  round: number | null
  skip_reason: string | null
  inherited_from_revision: number | null
}

type Assessment = {
  target_id: string
  kind: 'task' | 'requirement' | 'finding'
  status: 'covered' | 'partial' | 'unresolved'
  reason: string
  quote: string
}

export type Coverage = {
  status: 'covered' | 'unresolved'
  assessments: Assessment[]
  unresolved_targets: string[]
}

export type SavedFinding = {
  id: string
  category: 'requirement_gap' | 'contradiction' | 'assumption' | 'unsupported_claim' | 'technical_risk' | 'tradeoff'
  severity: 'critical' | 'important' | 'minor'
  classification: 'assumption' | 'unverified'
  summary: string
  recommendation: string
  source: string
  quote: string
  requirement_ids: string[]
  round: number | null
}

export type SavedRebuttal = {
  finding_id: string
  decision: 'accept' | 'reject' | 'unresolved'
  reason: string
  proposal_author: string
  responded_by: string | null
  source: string
  quote: string
}

export type SessionDetail = Session & {
  final: string | null
  steps: Checkpoint[]
  final_verification: Coverage | null
  findings: SavedFinding[]
  rebuttals: SavedRebuttal[]
  rejected_findings: { summary: string; reason: string; round: number }[]
  stale_stages: string[]
  live: boolean
  recovery_required: boolean
  cloud_budget: { attempted_stages: string[]; limit: number; remaining: number } | null
  local_budget: { limit: number | null; charged: number | null; remaining: number | null; recorded: number }
  local_budget_blocked: boolean
  approval_expired: boolean
  preset_expired: boolean
  converged_at_round: number | null
  execution: { execution_revision: number; state_revision: number; context: number | null; timeout: number | null }
  execution_elapsed_seconds: number | null
  agent_catalog_revision?: number | null
  replacement: { stage: string; model: string } | null
  resumable: boolean
}

type LoadResult<T> = { data: T } | { error: string }

export function useHistoryRequest<T>(url: string | null, revision: number, follow?: (data: T) => boolean) {
  const [response, setResponse] = useState<{ url: string; revision: number; result: LoadResult<T> }>()

  useEffect(() => {
    if (!url) return
    const request = new AbortController()
    let timer: number | undefined
    async function load(path: string) {
      try {
        const reply = await fetch(path, { signal: request.signal })
        if (!reply.ok) {
          throw new Error(reply.status === 404 ? 'Session not found.' : 'Session data is unavailable.')
        }
        const data: T = await reply.json()
        if (request.signal.aborted) return
        setResponse({ url: path, revision, result: { data } })
        if (follow?.(data)) timer = window.setTimeout(() => void load(path), 1000)
      } catch (error) {
        if (!request.signal.aborted) {
          const message = error instanceof Error ? error.message : 'Session data is unavailable.'
          setResponse({ url: path, revision, result: { error: message } })
        }
      }
    }
    void load(url)
    return () => {
      request.abort()
      window.clearTimeout(timer)
    }
  }, [url, revision, follow])

  if (response?.url === url && response.revision === revision) return response.result
}

function routeFromHash() {
  if (window.location.hash === '#dashboard') return 'dashboard'
  if (window.location.hash === '#new') return 'new'
  if (window.location.hash === '#workflows') return 'workflows'
  if (window.location.hash === '#benchmarks') return 'benchmarks'
  if (window.location.hash === '#diagnostics') return 'diagnostics'
  if (window.location.hash === '#agents') return 'agents'
  if (window.location.hash === '#models') return 'models'
  if (window.location.hash === '#context') return 'context'
  return /^#session\/([a-f0-9]{32})$/.exec(window.location.hash)?.[1]
}

export function useHistoryRoute() {
  const [route, select] = useState(routeFromHash)
  useEffect(() => {
    const sync = () => select(routeFromHash())
    window.addEventListener('hashchange', sync)
    return () => window.removeEventListener('hashchange', sync)
  }, [])
  return route
}
