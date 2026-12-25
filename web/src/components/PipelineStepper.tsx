import type { Checkpoint, Coverage } from '../history'

type StepState = 'complete' | 'active' | 'warning' | 'failed' | 'pending'

type PipelinePhase = {
  id: string
  number: string
  label: string
  matches: (stage: string, step?: Checkpoint) => boolean
}

const phases: PipelinePhase[] = [
  {
    id: 'proposals',
    number: '01',
    label: 'Proposals',
    matches: (stage, step) => {
      const node = step?.node ?? stage.split(':')[0]
      return (
        node === 'ollama_proposal'
        || node === 'codex_proposal'
        || node === 'independent_proposals'
        || stage.startsWith('cloud_proposal:')
      )
    },
  },
  {
    id: 'cross_exam',
    number: '02',
    label: 'Cross-Exam',
    matches: (stage, step) => {
      const node = step?.node ?? stage.split(':')[0]
      return node === 'cross_examination' || stage.startsWith('cloud_review:')
    },
  },
  {
    id: 'rebuttal',
    number: '03',
    label: 'Rebuttal',
    matches: (stage, step) => (step?.node ?? stage.split(':')[0]) === 'rebuttal',
  },
  {
    id: 'revision',
    number: '04',
    label: 'Revision',
    matches: (stage, step) => (step?.node ?? stage.split(':')[0]) === 'revision',
  },
  {
    id: 'synthesis',
    number: '05',
    label: 'Synthesis',
    matches: (stage, step) => (step?.node ?? stage.split(':')[0]) === 'synthesis',
  },
  {
    id: 'coverage',
    number: '06',
    label: 'Coverage',
    matches: (stage, step) => (step?.node ?? stage.split(':')[0]) === 'final_verification',
  },
]

const stateLabels: Record<StepState, string> = {
  complete: 'Done',
  active: 'Running',
  warning: 'Check',
  failed: 'Failed',
  pending: 'Pending',
}

export function PipelineStepper({
  steps,
  status,
  finalVerification,
  onSelectStage,
}: {
  steps: Checkpoint[]
  status: string
  finalVerification: Coverage | null
  onSelectStage: (stage: string) => void
}) {
  const isActiveRun = status === 'running' || status === 'pausing'
  const phaseMatches = phases.map((phase) => steps.filter((step) => phase.matches(step.stage, step)))
  const lastCompletedIndex = phaseMatches.reduce((last, matches, index) => (matches.length > 0 ? index : last), -1)

  return (
    <div className="pipeline-stepper" role="region" aria-label="Deliberation pipeline">
      <ol>
        {phases.map((phase, index) => {
          const matches = phaseMatches[index]
          let state: StepState = 'pending'
          let subtitle = stateLabels.pending

          if (matches.length > 0) {
            const allSkipped = matches.every((step) => Boolean(step.skip_reason))
            if (phase.id === 'coverage' && finalVerification) {
              state = finalVerification.status === 'covered' ? 'complete' : 'warning'
              subtitle = finalVerification.status === 'covered' ? 'Covered' : 'Unresolved'
            } else if (allSkipped) {
              state = 'warning'
              subtitle = 'Skipped'
            } else {
              state = 'complete'
              subtitle = matches.length > 1 ? `${matches.length} passes` : 'Saved'
            }
          } else if (isActiveRun && index === lastCompletedIndex + 1) {
            state = 'active'
            subtitle = 'In progress'
          } else if (status === 'failed' && index === lastCompletedIndex + 1) {
            state = 'failed'
            subtitle = 'Failed'
          } else if (status === 'complete') {
            subtitle = 'Not run'
          }

          const targetStage = matches[0]?.stage

          return (
            <li key={phase.id}>
              <button
                type="button"
                className="pipeline-step-btn"
                data-state={state}
                disabled={!targetStage}
                onClick={() => targetStage && onSelectStage(targetStage)}
                aria-label={`${phase.number}. ${phase.label}: ${subtitle}`}
              >
                <span className="pipeline-step-top">
                  <span className="pipeline-step-num">{phase.number}</span>
                  <span className="pipeline-step-dot" aria-hidden="true" />
                </span>
                <span className="pipeline-step-label">{phase.label}</span>
                <span className="pipeline-step-state">{subtitle}</span>
              </button>
            </li>
          )
        })}
      </ol>
    </div>
  )
}
