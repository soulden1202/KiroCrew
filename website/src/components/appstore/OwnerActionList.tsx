import { ShieldCheck } from 'lucide-react'
import { i18nT } from '../../i18n/t'
import type { DeclaredOwnerAction, OwnerActionRisk } from './ownerActions'

const RISK_KEYS: Record<OwnerActionRisk, string> = {
  low: 'components.appstore.ownerActions.risk_low',
  high: 'components.appstore.ownerActions.risk_high',
  owner_types: 'components.appstore.ownerActions.risk_owner_types',
  no_question: 'components.appstore.ownerActions.risk_no_question',
}

/**
 * The owner actions an app's tools may ask you for: the install card lists the ones
 * installing approves, the app's page the ones an update holds back. Each row is the
 * kind, core's words for an app's own kind, and who may answer it for you.
 */
export function OwnerActionList({ actions, testId }: { actions: DeclaredOwnerAction[]; testId: string }) {
  if (!actions.length) return null
  return (
    <div className="flex flex-col gap-1.5 rounded-lg border border-border bg-[color-mix(in_srgb,var(--card)_88%,transparent)] px-3.5 py-3" data-testid={testId}>
      <div className="flex items-center gap-2 font-semibold text-text">
        <ShieldCheck size={14} className="shrink-0" />
        <span>{i18nT('components.appstore.ownerActions.heading')}</span>
      </div>
      <ul className="flex flex-col gap-1">
        {actions.map(action => (
          <li key={action.kind} className="text-text leading-relaxed" data-testid={`${testId}-${action.kind}`}>
            <code className="bg-bg-elevated border border-border px-1.5 py-0.5 rounded text-[11px] text-text break-all">{action.kind}</code>
            {action.words && <span> {action.words}</span>}
            <span className="text-muted"> · {i18nT(RISK_KEYS[action.risk])}</span>
          </li>
        ))}
      </ul>
    </div>
  )
}
