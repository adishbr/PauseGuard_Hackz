import type { MessageKey } from '../locales/en.ts'
import type { Locale, Translate } from '../locales/messages.ts'
import type { PayerPayment } from '../types/payment.ts'

export type TimeoutSignalId =
  | 'new_recipient'
  | 'high_amount'
  | 'coercion_purpose'
  | 'rapid_attempts'
  | 'network_link'
  | 'cold_start'
  | 'alert_threshold'
  | 'unusual_pattern'

const SIGNAL_CLAUSE_KEY: Record<TimeoutSignalId, MessageKey> = {
  new_recipient: 'timeoutClauseNewRecipient',
  high_amount: 'timeoutClauseHighAmount',
  coercion_purpose: 'timeoutClauseCoercionPurpose',
  rapid_attempts: 'timeoutClauseRapidAttempts',
  network_link: 'timeoutClauseNetworkLink',
  cold_start: 'timeoutClauseColdStart',
  alert_threshold: 'timeoutClauseAlertThreshold',
  unusual_pattern: 'timeoutClauseUnusualPattern',
}

const SIGNAL_ORDER: readonly TimeoutSignalId[] = [
  'new_recipient',
  'high_amount',
  'coercion_purpose',
  'rapid_attempts',
  'network_link',
  'cold_start',
  'alert_threshold',
  'unusual_pattern',
]

const IGNORED_CODES: ReadonlySet<string> = new Set([
  'RETRY_OF_PARENT',
  'RC_NO_RISK_INDICATORS',
  'RC_NORMAL_PAYMENT_PATTERN',
  'RC_NORMAL_COMMERCIAL_FLOW',
  'RC_FAMILIAR_BENEFICIARY_WITHIN_BASELINE',
  'RC_COLD_START_LOW_VALUE_ALLOWED',
  'RC_ADVISORY_SCORE_UNAVAILABLE',
  'RC_ADVISORY_EVALUATION_TIMEOUT',
  'RC_ADVISORY_EVALUATION_ERROR',
])

const HIGH_AMOUNT_CODES: ReadonlySet<string> = new Set([
  'RC_LARGE_DEVIATION',
  'RC_LARGE_AMOUNT_DEVIATION',
  'RC_BEHAVIORAL_BASELINE_DEVIATION',
  'RC_EXTREME_BASELINE_DEVIATION',
  'RC_MODERATE_DEVIATION',
  'RC_SLIGHT_DEVIATION',
  'RC_COMMERCIAL_BASELINE_DEVIATION',
  'RC_COMMERCIAL_EXTREME_DEVIATION',
])

const VELOCITY_CODES: ReadonlySet<string> = new Set([
  'RC_ADVISORY_VELOCITY_STRUCTURING',
  'RC_STRUCTURING_SUSPECTED',
])

const GRAPH_CODES: ReadonlySet<string> = new Set([
  'RC_ADVISORY_GRAPH_PROXIMITY',
  'RC_ADVISORY_MULE_GRAPH_PROXIMITY',
  'RC_ADVISORY_MULE_CLUSTER_HIGH_RISK',
  'RC_ADVISORY_MULE_GRAPH_ADJACENT',
  'RC_MULE_GRAPH_PROXIMITY',
  'RC_MULE_GRAPH_ADJACENT',
])

const COERCION_CODES: ReadonlySet<string> = new Set([
  'RC_COERCION_PURPOSE',
  'RC_COERCION_TRANSCRIPT',
  'RC_ADVISORY_TRANSCRIPT_COERCION',
  'RC_SUSPICIOUS_PURPOSE_COERCION_WARNING',
  'RC_COERCION_ON_COMMERCIAL_ACCOUNT',
  'RC_PROMPT_INJECTION_SUSPECTED',
])

const THRESHOLD_CODES: ReadonlySet<string> = new Set([
  'RC_CUSTOMER_ALERT_PREFERENCE',
  'RC_USER_NOTIFICATION_PREFERENCE_EXCEEDED',
])

const UNUSUAL_PATTERN_CODES: ReadonlySet<string> = new Set([
  'RC_ADVISORY_SCORE_ELEVATED',
  'RC_ADVISORY_SCORE_CRITICAL',
])

function classifyCode(code: string): TimeoutSignalId | null {
  const normalized = code.trim()
  if (!normalized || IGNORED_CODES.has(normalized)) return null
  if (normalized === 'RC_NEW_BENEFICIARY') return 'new_recipient'
  if (HIGH_AMOUNT_CODES.has(normalized) || normalized.includes('DEVIATION')) return 'high_amount'
  if (COERCION_CODES.has(normalized) || normalized.startsWith('RC_COERCION_')) {
    return 'coercion_purpose'
  }
  if (VELOCITY_CODES.has(normalized) || normalized.includes('STRUCTURING') || normalized.includes('VELOCITY')) {
    return 'rapid_attempts'
  }
  if (GRAPH_CODES.has(normalized) || normalized.includes('MULE') || normalized.includes('GRAPH')) {
    return 'network_link'
  }
  if (normalized === 'RC_COLD_START_UNVERIFIED_HISTORY') return 'cold_start'
  if (THRESHOLD_CODES.has(normalized) || normalized.includes('PREFERENCE')) return 'alert_threshold'
  if (UNUSUAL_PATTERN_CODES.has(normalized)) return 'unusual_pattern'
  return null
}

function capitalizeFirst(text: string): string {
  if (!text) return text
  return text.charAt(0).toUpperCase() + text.slice(1)
}

function joinClausesIntoSentence(clauses: readonly string[], locale: Locale): string {
  if (clauses.length === 0) return ''
  if (locale === 'en') {
    if (clauses.length === 1) {
      return `${capitalizeFirst(clauses[0])}.`
    }
    if (clauses.length === 2) {
      return `${capitalizeFirst(clauses[0])}, and ${clauses[1]}.`
    }
    const leading = clauses.slice(0, -1)
    const last = clauses[clauses.length - 1]
    return `${capitalizeFirst(leading[0])}, ${leading.slice(1).join(', ')}, and ${last}.`
  }

  const conjunction: Record<Exclude<Locale, 'en'>, string> = {
    kn: ' ಮತ್ತು ',
    hi: ', और ',
    te: ', మరియు ',
  }
  const terminal = locale === 'hi' ? '।' : '.'
  if (clauses.length === 1) {
    return `${clauses[0]}${terminal}`
  }
  if (clauses.length === 2) {
    return `${clauses[0]}${conjunction[locale]}${clauses[1]}${terminal}`
  }
  return `${clauses.slice(0, -1).join(', ')}${conjunction[locale]}${clauses[clauses.length - 1]}${terminal}`
}

export interface RuleBasedTimeoutGuidance {
  readonly adviserKind: 'rule_based'
  readonly isGuardianTimeout: boolean
  readonly headline: string
  readonly detail: string
  readonly explanation: string
  readonly activeSignals: readonly TimeoutSignalId[]
  readonly nextSteps: readonly [string, string]
  readonly canApprove: false
  readonly canReject: false
  readonly canRelease: false
  readonly canExecute: false
}

/**
 * Local deterministic rule-based adviser for Tier 3 fallback / Guardian timeout holds.
 *
 * Security & Honesty Invariants:
 * - Only activates when authoritative backend status is `AWAITING_FALLBACK_REVIEW`.
 * - Transforms only actual backend `reason_codes` into plain language; never invents signals
 *   and never accuses or labels a recipient a scammer.
 * - Strictly advisory (`canApprove = canReject = canRelease = canExecute = false`).
 */
export function buildTimeoutGuidance(
  payment: Pick<PayerPayment, 'status' | 'guardian_deadline' | 'fallback_activated_at' | 'reason_codes'>,
  locale: Locale,
  t: Translate,
): RuleBasedTimeoutGuidance | null {
  if (payment.status !== 'AWAITING_FALLBACK_REVIEW') {
    return null
  }

  const isGuardianTimeout =
    payment.guardian_deadline !== null || Boolean(payment.fallback_activated_at)

  const presentSet = new Set<TimeoutSignalId>()
  for (const code of payment.reason_codes) {
    const signal = classifyCode(code)
    if (signal) presentSet.add(signal)
  }

  // Drop generic 'unusual_pattern' if specific underlying behavioral/velocity/graph/coercion signals are already present
  if (
    presentSet.has('unusual_pattern') &&
    (presentSet.has('new_recipient') ||
      presentSet.has('high_amount') ||
      presentSet.has('coercion_purpose') ||
      presentSet.has('rapid_attempts') ||
      presentSet.has('network_link'))
  ) {
    presentSet.delete('unusual_pattern')
  }

  const orderedSignals = SIGNAL_ORDER.filter((sig) => presentSet.has(sig))
  const clauses = orderedSignals.map((sig) => t(SIGNAL_CLAUSE_KEY[sig]))
  const explanation =
    clauses.length > 0 ? joinClausesIntoSentence(clauses, locale) : t('timeoutNeutralFallback')

  return {
    adviserKind: 'rule_based',
    isGuardianTimeout,
    headline: isGuardianTimeout ? t('timeoutExpiredHeadline') : t('noGuardianTitle'),
    detail: isGuardianTimeout ? t('timeoutExpiredDetail') : t('noGuardianDetail'),
    explanation,
    activeSignals: orderedSignals,
    nextSteps: [t('timeoutNextStepCall'), t('timeoutNextStepUnpaid')],
    canApprove: false,
    canReject: false,
    canRelease: false,
    canExecute: false,
  }
}

const retryKeyByPaymentId = new Map<string, string>()

/**
 * Allocates one fresh idempotency key for retrying a specific held payment, and
 * reuses that exact key across repeated taps on the same retry action so retries
 * can never create duplicate child payments or duplicate mock debits.
 */
export function getOrCreateRetryKey(paymentId: string): string {
  const existing = retryKeyByPaymentId.get(paymentId)
  if (existing) return existing
  const fresh = `retry:${paymentId}:${crypto.randomUUID()}`
  retryKeyByPaymentId.set(paymentId, fresh)
  return fresh
}

export function clearRetryKeyCache(): void {
  retryKeyByPaymentId.clear()
}
