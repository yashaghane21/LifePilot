// Cards for tool results (Phase 3.5a) and approvals (ApprovalCard: wired up in 3.5b).
import { Icon } from '../../components/ui/Icon'

export interface ToolResultCardProps {
  tool: string
  ok: boolean
  title: string
  fields: { label: string; value: string }[]
  recordRef: string | null
}

/** The verified result of one action. Values come from the database read-back, not the model. */
export function ToolResultCard({ tool, ok, title, fields, recordRef }: ToolResultCardProps) {
  const verified = ok
  return (
    <div className="overflow-hidden rounded-2xl border border-line">
      <div
        className={`flex items-center justify-between gap-3 px-4 py-2.5 text-[13px] font-semibold ${
          verified ? 'bg-success-soft text-success' : 'bg-warning-soft text-warning'
        }`}
      >
        <span className="flex items-center gap-2">
          <Icon name={verified ? 'check' : 'warning'} size={16} strokeWidth={2.5} />
          {title}
        </span>
        <span className="font-mono text-xs font-medium">{tool}</span>
      </div>
      <dl className="m-0 grid grid-cols-[repeat(auto-fit,minmax(110px,1fr))] gap-3 px-4 py-3.5">
        {fields.map((field) => (
          <div key={field.label} className="flex flex-col gap-0.5">
            <dt className="text-xs text-muted">{field.label}</dt>
            <dd className="m-0 text-[15px] font-semibold">{field.value}</dd>
          </div>
        ))}
      </dl>
      {recordRef && (
        <p className="m-0 px-4 pb-3 text-xs text-muted">Stored as {recordRef} · read back from the database</p>
      )}
    </div>
  )
}

export type ApprovalStatus = 'pending' | 'approved' | 'rejected' | 'done' | 'failed' | 'expired'

const STATUS_TEXT: Record<ApprovalStatus, string> = {
  pending: 'Needs your approval',
  approved: 'Approved',
  done: 'Approved · done',
  failed: 'Approved · did not work',
  rejected: 'Cancelled · nothing was changed',
  expired: 'Expired · nothing was changed',
}

export interface ApprovalCardProps {
  summary: string
  confirmLabel: string
  status: ApprovalStatus
  fields: { label: string; value: string }[]
  /** Omit to show the card read-only (e.g. while the reply is still streaming). */
  onDecide?: (approve: boolean) => void
  busy?: boolean
  error?: string | null
}

/** A sensitive action proposed by the assistant. Nothing happens until the user decides. */
export function ApprovalCard({ summary, confirmLabel, status, fields, onDecide, busy = false, error }: ApprovalCardProps) {
  const pending = status === 'pending'
  return (
    <div className={`flex flex-col gap-3 rounded-2xl border p-4 ${pending ? 'border-warning-line' : 'border-line'}`}>
      <span className={`flex items-center gap-2 text-sm font-semibold ${pending ? 'text-warning' : 'text-muted'}`}>
        <Icon name={status === 'done' ? 'check' : 'warning'} />
        {STATUS_TEXT[status]}
      </span>
      <p className="m-0 text-[15px] leading-7">{summary}</p>
      {fields.length > 0 && (
        <dl className="m-0 grid grid-cols-[repeat(auto-fit,minmax(110px,1fr))] gap-3">
          {fields.map((field) => (
            <div key={field.label} className="flex flex-col gap-0.5">
              <dt className="text-xs text-muted">{field.label}</dt>
              <dd className="m-0 text-[15px] font-semibold">{field.value}</dd>
            </div>
          ))}
        </dl>
      )}
      {error && (
        <p role="alert" className="m-0 text-sm font-medium text-warning">
          {error}
        </p>
      )}
      {pending && onDecide && (
        <div className="flex flex-wrap gap-2.5">
          <button
            type="button"
            disabled={busy}
            onClick={() => onDecide(false)}
            className="h-10 cursor-pointer rounded-full border border-line bg-transparent px-4 text-sm font-semibold text-ink hover:bg-bubble disabled:cursor-wait disabled:opacity-60"
          >
            Cancel
          </button>
          <button
            type="button"
            disabled={busy}
            onClick={() => onDecide(true)}
            className="h-10 cursor-pointer rounded-full border-none bg-danger px-4 text-sm font-semibold text-white hover:opacity-90 disabled:cursor-wait disabled:opacity-60"
          >
            {busy ? 'Working…' : confirmLabel}
          </button>
        </div>
      )}
      {pending && !onDecide && (
        <p className="m-0 text-xs text-muted">You can approve or cancel once the reply has finished.</p>
      )}
    </div>
  )
}
