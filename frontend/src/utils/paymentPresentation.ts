import type { ComponentProps } from 'react'
import { purposes } from '../../mocks/scenarios.ts'
import type { Icon } from '../components/Icon.tsx'
import type { MessageKey } from '../locales/en.ts'
import { languages } from '../locales/messages.ts'
import type { Locale, Translate } from '../locales/messages.ts'
import { formatRupees } from '../services/demoSession.ts'
import { terminalStatuses } from '../types/payment.ts'
import type { PayerPayment, PaymentEventItem, Status } from '../types/payment.ts'
import { resolveRecipientDisplayName } from './recipients.ts'

export type IconName = ComponentProps<typeof Icon>['name']
export type StatusTone = 'mint' | 'caution' | 'danger' | 'neutral'

export interface PayerStatusMeta {
  badgeKey: MessageKey
  titleKey: MessageKey
  detailKey: MessageKey
  tone: StatusTone
  icon: IconName
}

export const PAYER_STATUS_META: Record<Status, PayerStatusMeta> = {
  CREATED: {
    badgeKey: 'statusBadgeCreated',
    titleKey: 'createdTitle',
    detailKey: 'createdDetail',
    tone: 'caution',
    icon: 'clock',
  },
  AWAITING_WARNING: {
    badgeKey: 'statusBadgeWarning',
    titleKey: 'warningTitle',
    detailKey: 'warningDetail',
    tone: 'caution',
    icon: 'alertTriangle',
  },
  AWAITING_STEP_UP: {
    badgeKey: 'statusBadgeStepUp',
    titleKey: 'stepUpTitle',
    detailKey: 'stepUpDetail',
    tone: 'caution',
    icon: 'shield',
  },
  AWAITING_GUARDIAN: {
    badgeKey: 'statusBadgeGuardian',
    titleKey: 'waitingTitle',
    detailKey: 'waitingDetail',
    tone: 'caution',
    icon: 'clock',
  },
  AWAITING_FALLBACK_REVIEW: {
    badgeKey: 'statusBadgeFallback',
    titleKey: 'fallbackTitle',
    detailKey: 'fallbackDetail',
    tone: 'caution',
    icon: 'lock',
  },
  READY_TO_EXECUTE: {
    badgeKey: 'statusBadgeReady',
    titleKey: 'readyTitle',
    detailKey: 'readyDetail',
    tone: 'mint',
    icon: 'shieldCheck',
  },
  EXECUTED: {
    badgeKey: 'statusBadgeExecuted',
    titleKey: 'executedTitle',
    detailKey: 'executedDetail',
    tone: 'mint',
    icon: 'checkCircle',
  },
  REJECTED: {
    badgeKey: 'statusBadgeRejected',
    titleKey: 'rejectedTitle',
    detailKey: 'rejectedDetail',
    tone: 'danger',
    icon: 'shieldAlert',
  },
  CANCELLED: {
    badgeKey: 'statusBadgeCancelled',
    titleKey: 'cancelledTitle',
    detailKey: 'cancelledDetail',
    tone: 'neutral',
    icon: 'xCircle',
  },
  EXPIRED: {
    badgeKey: 'statusBadgeExpired',
    titleKey: 'expiredTitle',
    detailKey: 'expiredDetail',
    tone: 'neutral',
    icon: 'clock',
  },
  FAILED: {
    badgeKey: 'statusBadgeFailed',
    titleKey: 'failedTitle',
    detailKey: 'failedDetail',
    tone: 'danger',
    icon: 'shieldAlert',
  },
}

const BENIGN_BASELINE_CODES: ReadonlySet<string> = new Set([
  'RC_NO_RISK_INDICATORS',
  'RC_NORMAL_PAYMENT_PATTERN',
  'RC_NORMAL_COMMERCIAL_FLOW',
  'RC_FAMILIAR_BENEFICIARY_WITHIN_BASELINE',
  'RC_COLD_START_LOW_VALUE_ALLOWED',
])

export const REASON_CODE_KEYS: ReadonlyMap<string, MessageKey> = new Map<string, MessageKey>([
  ['RC_NEW_BENEFICIARY', 'newRecipient'],
  ['RC_LARGE_DEVIATION', 'largeDeviation'],
  ['RC_LARGE_AMOUNT_DEVIATION', 'largeDeviation'],
  ['RC_MODERATE_DEVIATION', 'baselineDeviationReason'],
  ['RC_SLIGHT_DEVIATION', 'baselineDeviationReason'],
  ['RC_BEHAVIORAL_BASELINE_DEVIATION', 'baselineDeviationReason'],
  ['RC_EXTREME_BASELINE_DEVIATION', 'largeDeviation'],
  ['RC_COMMERCIAL_BASELINE_DEVIATION', 'baselineDeviationReason'],
  ['RC_COMMERCIAL_EXTREME_DEVIATION', 'largeDeviation'],
  ['RC_COERCION_PURPOSE', 'coercion'],
  ['RC_COERCION_TRANSCRIPT', 'coercion'],
  ['RC_ADVISORY_TRANSCRIPT_COERCION', 'coercion'],
  ['RC_SUSPICIOUS_PURPOSE_COERCION_WARNING', 'coercion'],
  ['RC_COERCION_ON_COMMERCIAL_ACCOUNT', 'coercion'],
  ['RC_PROMPT_INJECTION_SUSPECTED', 'coercion'],
  ['RC_CUSTOMER_ALERT_PREFERENCE', 'alertPreference'],
  ['RC_USER_NOTIFICATION_PREFERENCE_EXCEEDED', 'alertPreference'],
  ['RC_ADVISORY_VELOCITY_STRUCTURING', 'velocityStructuringReason'],
  ['RC_STRUCTURING_SUSPECTED', 'velocityStructuringReason'],
  ['RC_ADVISORY_GRAPH_PROXIMITY', 'graphProximityReason'],
  ['RC_ADVISORY_MULE_GRAPH_PROXIMITY', 'graphProximityReason'],
  ['RC_ADVISORY_MULE_CLUSTER_HIGH_RISK', 'graphProximityReason'],
  ['RC_ADVISORY_MULE_GRAPH_ADJACENT', 'graphProximityReason'],
  ['RC_MULE_GRAPH_PROXIMITY', 'graphProximityReason'],
  ['RC_MULE_GRAPH_ADJACENT', 'graphProximityReason'],
  ['RC_ADVISORY_SCORE_ELEVATED', 'elevatedAdvisoryReason'],
  ['RC_ADVISORY_SCORE_CRITICAL', 'elevatedAdvisoryReason'],
  ['RC_COLD_START_UNVERIFIED_HISTORY', 'coldStartReason'],
  ['RC_SAFE_LOCK_ENGAGED', 'safeLockReason'],
  ['RC_HARD_BLACKLIST', 'hardBlacklistReason'],
  ['RC_CONFIRMED_FRAUD_REGISTRY', 'hardBlacklistReason'],
  ['RC_REGISTRY_HIGH_RISK', 'hardBlacklistReason'],
])

export function filterDisplayableReasons(codes: readonly string[]): string[] {
  return codes.filter((code) => !BENIGN_BASELINE_CODES.has(code))
}

export function translateReasonCode(code: string, t: Translate): string {
  const mapped = REASON_CODE_KEYS.get(code)
  if (mapped) return t(mapped)
  if (code.startsWith('RC_COERCION_')) return t('coercion')
  if (code.includes('PREFERENCE')) return t('alertPreference')
  if (code.includes('DEVIATION')) return t('baselineDeviationReason')
  if (code.includes('MULE') || code.includes('GRAPH')) return t('graphProximityReason')
  if (code.includes('VELOCITY') || code.includes('STRUCTURING')) return t('velocityStructuringReason')
  if (code.startsWith('RC_')) return t('genericReason')
  return code
}

export function formatPurposeLabel(purpose: string, t: Translate): string {
  if (Object.hasOwn(purposes, purpose)) {
    return t(purpose as keyof typeof purposes)
  }
  const cleaned = purpose.replace(/_/g, ' ').trim()
  return cleaned ? cleaned.charAt(0).toUpperCase() + cleaned.slice(1) : purpose
}

export function formatTimestamp(
  iso: string | null | undefined,
  locale: Locale,
  options?: Intl.DateTimeFormatOptions,
): string | null {
  if (!iso) return null
  const ms = Date.parse(iso)
  if (!Number.isFinite(ms)) return null
  return new Intl.DateTimeFormat(
    languages[locale].region,
    options ?? {
      dateStyle: 'medium',
      timeStyle: 'short',
    },
  ).format(new Date(ms))
}

export function formatTimeOnly(iso: string | null | undefined, locale: Locale): string | null {
  return formatTimestamp(iso, locale, { hour: '2-digit', minute: '2-digit' })
}

export function formatDateHeading(iso: string | null | undefined, locale: Locale, t: Translate): string {
  if (!iso) return t('timestampUnavailable')
  const ms = Date.parse(iso)
  if (!Number.isFinite(ms)) return t('timestampUnavailable')
  return new Intl.DateTimeFormat(languages[locale].region, {
    weekday: 'short',
    day: 'numeric',
    month: 'short',
    year: 'numeric',
  }).format(new Date(ms))
}

export interface DateGroupedPayments {
  dateKey: string
  heading: string
  items: PayerPayment[]
}

export function groupPaymentsByDate(
  items: readonly PayerPayment[],
  locale: Locale,
  t: Translate,
): DateGroupedPayments[] {
  const groups: DateGroupedPayments[] = []
  const byKey = new Map<string, DateGroupedPayments>()

  for (const item of items) {
    const ms = item.created_at ? Date.parse(item.created_at) : Number.NaN
    const d = Number.isFinite(ms) ? new Date(ms) : null
    // Group by local calendar date YYYY-MM-DD so time-of-day display and date header match
    const dateKey = d
      ? `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`
      : 'unrecorded'
    let group = byKey.get(dateKey)
    if (!group) {
      group = {
        dateKey,
        heading: d ? formatDateHeading(item.created_at, locale, t) : t('timestampUnavailable'),
        items: [],
      }
      byKey.set(dateKey, group)
      groups.push(group)
    }
    group.items.push(item)
  }

  return groups
}

export interface DebitOutcomePresentation {
  headline: string
  tone: StatusTone
}

export function describeDebitOutcome(
  payment: PayerPayment,
  locale: Locale,
  t: Translate,
): DebitOutcomePresentation {
  const region = languages[locale].region
  const debited = payment.debited_amount_paise

  if (payment.status === 'EXECUTED' && typeof debited === 'number' && debited > 0) {
    return {
      headline: `${formatRupees(debited, region)} ${t('debitedCompleted')}`,
      tone: 'mint',
    }
  }
  if (typeof debited === 'number' && debited === 0) {
    if (terminalStatuses.has(payment.status) && payment.status !== 'EXECUTED') {
      return {
        headline: t('debitedZeroStopped'),
        tone: payment.status === 'REJECTED' || payment.status === 'FAILED' ? 'danger' : 'neutral',
      }
    }
    return {
      headline: t('debitedZeroPending'),
      tone: 'caution',
    }
  }
  return {
    headline: t('debitedLegacyUnknown'),
    tone: 'neutral',
  }
}

export function describeEventLabel(event: PaymentEventItem, t: Translate): string {
  switch (event.event_type) {
    case 'SYNTHETIC_HISTORY_IMPORTED':
      return t('eventSyntheticImported')
    case 'SYNTHETIC_SETTLEMENT_RECORDED':
      return t('eventSyntheticSettled')
    case 'PAYMENT_CREATED':
      return t('eventCreated')
    case 'WARNING_ACKNOWLEDGED':
    case 'PAYMENT_WARNING_ACKNOWLEDGED':
      return t('eventWarningAck')
    case 'STEP_UP_VERIFIED':
      return t('eventStepUpVerified')
    case 'GUARDIAN_DECISION':
    case 'GUARDIAN_DECISION_RECORDED':
    case 'GUARDIAN_APPROVED':
    case 'GUARDIAN_REJECTED':
      return t('eventGuardianDecision')
    case 'FALLBACK_ACTIVATED':
    case 'FALLBACK_REVIEW_ACTIVATED':
    case 'GUARDIAN_DEADLINE_EXPIRED':
    case 'GUARDIAN_WINDOW_EXPIRED':
      return t('eventFallbackActivated')
    case 'PAYMENT_CANCELLED':
      return t('eventCancelled')
    case 'PAYMENT_CONFIRMED':
    case 'PAYMENT_EXECUTED':
    case 'PAYMENT_CONFIRMED_EXECUTED':
      return t('eventExecuted')
    default:
      return event.event_type.replace(/_/g, ' ')
  }
}

export function getRecipientName(payment: PayerPayment): string {
  return resolveRecipientDisplayName(payment.beneficiary_id, payment.beneficiary_display_name)
}
