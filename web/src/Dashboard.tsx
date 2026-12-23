import { executablePresetNames, type Session } from './history'

const groups = [
  { id: 'active', title: 'Active sessions', statuses: ['running', 'pausing', 'paused'] },
  { id: 'attention', title: 'Needs attention', statuses: ['failed', 'interrupted'] },
  { id: 'drafts', title: 'Drafts to review', statuses: ['draft'] },
  { id: 'complete', title: 'Recently completed', statuses: ['complete'], limit: 5 },
  { id: 'cancelled', title: 'Cancelled sessions', statuses: ['cancelled'] },
]

type DashboardProps = {
  sessions: Session[] | undefined
  error: string | undefined
  onRefresh: () => void
  onSelect: () => void
  formatTitle: (task: string) => string
  formatDate: (createdAt: string) => string
}

export function Dashboard({ sessions, error, onRefresh, onSelect, formatTitle, formatDate }: DashboardProps) {
  return (
    <>
      <header className="detail-heading"><h2>Dashboard</h2></header>
      {error && <div className="sheet run-form form-message">
        <p role="alert">{error}</p>
        <button type="button" className="button quiet" onClick={onRefresh}>Try again</button>
      </div>}
      {!error && sessions === undefined && <p className="message" role="status">Loading sessions…</p>}
      {!error && sessions?.length === 0 && <section className="sheet run-form" aria-labelledby="dashboard-empty">
        <h3 id="dashboard-empty">No saved sessions yet</h3>
        <p className="message">Start a session to review its progress and results here.</p>
        <div className="session-actions">
          <a className="button" href="#new" onClick={onSelect}>New session</a>
        </div>
      </section>}
      {sessions && groups.map((group) => {
        const matching = sessions.filter((session) => group.statuses.includes(session.status))
        const rows = group.limit === undefined ? matching : matching.slice(0, group.limit)
        if (!rows.length) return null
        const titleId = `dashboard-${group.id}`
        return (
          <section className="sheet" key={group.id} aria-labelledby={titleId}>
            <header className="section-heading"><h3 id={titleId}>{group.title}</h3></header>
            <ul>
              {rows.map((session) => (
                <li key={session.id}>
                  <a className="session-link" href={`#session/${session.id}`} onClick={onSelect}>
                    <strong>{formatTitle(session.task)}</strong>
                    <span className="session-meta">
                      <span>{session.preset ? `${executablePresetNames[session.preset]} preset` : session.mode === 'hybrid' ? 'Hybrid' : 'Local'}</span>
                      <span className="status" data-status={session.status}>{session.status.replaceAll('_', ' ')}</span>
                    </span>
                    <span className="saved-at">{formatDate(session.created_at)}</span>
                  </a>
                </li>
              ))}
            </ul>
          </section>
        )
      })}
    </>
  )
}
