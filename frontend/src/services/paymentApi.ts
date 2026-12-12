import { z } from 'zod'
import { demoReviewDurationHeader, parseReviewDuration } from '../../mocks/reviewPreference.ts'
import type { ReviewDuration } from '../../mocks/reviewPreference.ts'
import { sessionExpired } from './accountApi.ts'
import { isRealBackendMode } from './backendMode.ts'
import type { MessageKey } from '../locales/en.ts'
import type { Role } from '../types/payment.ts'
import type {
  CreatePayment,
  GuardianPayment,
  PayerPayment,
  PaymentEventItem,
  PaymentHistoryPage,
  PaymentHistoryQuery,
  PaymentRiskExplanation,
} from '../types/payment.ts'
import { parsePayment } from './paymentResponse.ts'

export class ApiError extends Error {
  readonly key: MessageKey
  readonly status: number

  constructor(key: MessageKey, status = 0) {
    super(key)
    this.key = key
    this.status = status
  }
}

export function paymentError(error: unknown): ApiError {
  return error instanceof ApiError ? error : new ApiError('requestFailed')
}

function httpError(status: number, detail = '') {
  const lower = detail.toLowerCase()
  if (status === 423 || lower.includes('safe-lock')) {
    return new ApiError('safeLockBlocked', status)
  }
  if (lower.includes('insufficient') && lower.includes('balance')) {
    return new ApiError('insufficientBalance', status)
  }
  if (lower.includes('no enrolled guardian')) {
    return new ApiError('noGuardianEnrolled', status)
  }
  if (status === 409) {
    if (lower.includes('already been executed')) return new ApiError('alreadyExecuted', status)
    if (lower.includes('deadline') || lower.includes('review has closed')) {
      return new ApiError('reviewWindowClosed', status)
    }
    if (lower.includes('invalidated')) return new ApiError('approvalInvalidated', status)
    return new ApiError('conflict', status)
  }
  if (status === 401 || status === 403) return new ApiError('accessError', status)
  if (status === 404) return new ApiError('notFound', status)
  if ([400, 413, 422].includes(status)) return new ApiError('invalidRequest', status)
  return new ApiError('requestFailed', status)
}

async function readErrorDetail(response: Response): Promise<string> {
  const data = (await response.json().catch(() => undefined)) as { detail?: unknown } | undefined
  return typeof data?.detail === 'string' ? data.detail : ''
}

function isActionAck(payload: unknown, expectedId?: string): payload is { payment_id: string; status: string } {
  if (!payload || typeof payload !== 'object' || Array.isArray(payload)) return false
  const record = payload as Record<string, unknown>
  return (
    typeof record.payment_id === 'string' &&
    typeof record.status === 'string' &&
    (!expectedId || record.payment_id === expectedId)
  )
}

async function fetchRiskReasons(token: string, id: string, signal?: AbortSignal): Promise<string[]> {
  try {
    const response = await fetch(`/api/v2/payments/${encodeURIComponent(id)}/risk`, {
      headers: { Authorization: `Bearer ${token}` },
      cache: 'no-store',
      signal,
    })
    if (!response.ok) return []
    const data = (await response.json().catch(() => undefined)) as { reasons?: unknown } | undefined
    if (data && Array.isArray(data.reasons)) {
      return data.reasons.filter((item): item is string => typeof item === 'string')
    }
  } catch {
    // Risk explanation is advisory metadata; do not fail payment retrieval if unavailable.
  }
  return []
}

async function request<R extends Role>(role: R, token: string, path: string, options: {
  body?: object
  id?: string
  signal?: AbortSignal
  demoReviewDuration?: ReviewDuration
} = {}): Promise<{
  payment: R extends 'payer' ? PayerPayment : GuardianPayment
  serverOffset: number
  reviewDuration: ReviewDuration | undefined
}> {
  const { body, id, signal, demoReviewDuration } = options
  const timeout = AbortSignal.timeout(5_000)
  const startedAt = Date.now()
  try {
    const headers = new Headers({ Authorization: `Bearer ${token}` })
    if (body) headers.set('Content-Type', 'application/json')
    if (demoReviewDuration && !isRealBackendMode()) headers.set(demoReviewDurationHeader, String(demoReviewDuration))
    const response = await fetch(`/api/v2${path}`, {
      method: body ? 'POST' : 'GET',
      headers,
      body: body ? JSON.stringify(body) : undefined,
      cache: 'no-store',
      signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
    })
    if (response.status === 401) window.dispatchEvent(new CustomEvent(sessionExpired, { detail: token }))
    if (!response.ok) throw httpError(response.status, await readErrorDetail(response))

    // HTTP Date has second precision. The midpoint limits skew from request latency.
    const serverDate = Date.parse(response.headers.get('Date') ?? '')
    const measuredOffset = serverDate + 500 - (startedAt + Date.now()) / 2
    const serverOffset = Number.isFinite(measuredOffset) && Math.abs(measuredOffset) >= 1_000 ? measuredOffset : 0
    const payload: unknown = await response.json().catch(() => undefined)
    if (timeout.aborted) throw new ApiError('requestTimeout')

    let payment = parsePayment(payload, role, id)
    if (!payment && body && id && isActionAck(payload, id)) {
      return await request(role, token, paymentPath(id), { id, signal })
    }
    if (!payment) throw new ApiError('invalidResponse')

    if (
      isRealBackendMode() &&
      role === 'payer' &&
      'reason_codes' in payment &&
      payment.reason_codes.length === 0 &&
      payment.tier > 0
    ) {
      const reasons = await fetchRiskReasons(token, payment.id, signal)
      if (reasons.length > 0) {
        payment = { ...payment, reason_codes: reasons }
      }
    }

    const reviewDuration = parseReviewDuration(response.headers.get(demoReviewDurationHeader))
    return { payment: payment as R extends 'payer' ? PayerPayment : GuardianPayment, serverOffset, reviewDuration }
  } catch (error) {
    if (error instanceof ApiError) throw error
    throw new ApiError(timeout.aborted ? 'requestTimeout' : 'networkError')
  }
}

const paymentPath = (id: string) => `/payments/${encodeURIComponent(id)}`

export interface AccountBalanceView {
  balance_paise: number
  currency: string
  ledger_entries_count: number
}

export async function getAccountBalance(
  token: string,
  signal?: AbortSignal,
): Promise<AccountBalanceView | null> {
  const timeout = AbortSignal.timeout(5_000)
  try {
    const response = await fetch('/api/v2/account/balance', {
      headers: { Authorization: `Bearer ${token}` },
      cache: 'no-store',
      signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
    })
    if (response.status === 401) window.dispatchEvent(new CustomEvent(sessionExpired, { detail: token }))
    if (!response.ok) return null
    const data = (await response.json().catch(() => undefined)) as Record<string, unknown> | undefined
    if (
      !data ||
      typeof data.balance_paise !== 'number' ||
      !Number.isSafeInteger(data.balance_paise) ||
      data.balance_paise < 0
    ) {
      return null
    }
    return {
      balance_paise: data.balance_paise,
      currency: typeof data.currency === 'string' ? data.currency : 'INR',
      ledger_entries_count:
        typeof data.ledger_entries_count === 'number' ? data.ledger_entries_count : 0,
    }
  } catch {
    return null
  }
}
export const createPayment = (token: string, input: CreatePayment, demoReviewDuration: ReviewDuration) =>
  request('payer', token, '/payments', { body: input, demoReviewDuration })

export const getPayment = <R extends Role>(role: R, token: string, id: string, signal: AbortSignal) =>
  request(role, token, paymentPath(id), { id, signal })

export async function listPayments(
  token: string,
  query: PaymentHistoryQuery = {},
  signal?: AbortSignal,
): Promise<PaymentHistoryPage> {
  const limit = Math.min(Math.max(1, Math.trunc(query.limit ?? 20)), 100)
  const offset = Math.max(0, Math.trunc(query.offset ?? 0))
  const params = new URLSearchParams()
  params.set('limit', String(limit))
  params.set('offset', String(offset))
  if (query.q?.trim()) params.set('q', query.q.trim())
  if (query.status?.trim()) params.set('status', query.status.trim())
  if (query.beneficiary_id?.trim()) params.set('beneficiary_id', query.beneficiary_id.trim())
  if (query.settled_only) params.set('settled_only', 'true')
  if (query.before?.trim()) params.set('before', query.before.trim())
  if (query.date_from?.trim()) params.set('date_from', query.date_from.trim())
  if (query.date_to?.trim()) params.set('date_to', query.date_to.trim())

  const timeout = AbortSignal.timeout(5_000)
  try {
    const response = await fetch(`/api/v2/payments?${params.toString()}`, {
      headers: { Authorization: `Bearer ${token}` },
      cache: 'no-store',
      signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
    })
    if (response.status === 401) window.dispatchEvent(new CustomEvent(sessionExpired, { detail: token }))
    if (!response.ok) throw httpError(response.status, await readErrorDetail(response))

    const payload: unknown = await response.json().catch(() => undefined)
    if (timeout.aborted) throw new ApiError('requestTimeout')
    if (!Array.isArray(payload)) throw new ApiError('invalidResponse')

    const items: PayerPayment[] = []
    for (const raw of payload) {
      const parsed = parsePayment(raw, 'payer')
      if (!parsed) throw new ApiError('invalidResponse')
      items.push(parsed)
    }

    const totalHeader = Number(response.headers.get('X-Total-Count'))
    const hasMoreHeader = response.headers.get('X-Has-More')
    const totalCount = Number.isFinite(totalHeader) && totalHeader >= 0
      ? Math.trunc(totalHeader)
      : offset + items.length
    const hasMore = hasMoreHeader === 'true'
      ? true
      : hasMoreHeader === 'false'
        ? false
        : items.length === limit && offset + items.length < totalCount

    return { items, totalCount, hasMore, limit, offset }
  } catch (error) {
    if (error instanceof ApiError) throw error
    throw new ApiError(timeout.aborted ? 'requestTimeout' : 'networkError')
  }
}

export async function getPaymentEvents(
  token: string,
  id: string,
  signal?: AbortSignal,
): Promise<PaymentEventItem[]> {
  const timeout = AbortSignal.timeout(5_000)
  try {
    const response = await fetch(`/api/v2${paymentPath(id)}/events`, {
      headers: { Authorization: `Bearer ${token}` },
      cache: 'no-store',
      signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
    })
    if (response.status === 401) window.dispatchEvent(new CustomEvent(sessionExpired, { detail: token }))
    if (!response.ok) throw httpError(response.status, await readErrorDetail(response))
    const payload: unknown = await response.json().catch(() => undefined)
    if (!Array.isArray(payload)) return []
    return payload
      .filter((row): row is Record<string, unknown> => Boolean(row) && typeof row === 'object' && !Array.isArray(row))
      .filter((row) => typeof row.event_type === 'string')
      .map((row) => ({
        id: typeof row.id === 'string' ? row.id : undefined,
        append_seq: typeof row.append_seq === 'number' ? row.append_seq : undefined,
        event_type: String(row.event_type),
        payment_id: typeof row.payment_id === 'string' ? row.payment_id : id,
        status: typeof row.status === 'string' ? row.status : undefined,
        actor_role: typeof row.actor_role === 'string' ? row.actor_role : undefined,
        timestamp: typeof row.timestamp === 'string' ? row.timestamp : null,
        created_at: typeof row.created_at === 'string' ? row.created_at : null,
        provenance: typeof row.provenance === 'string' ? row.provenance : null,
        is_synthetic: typeof row.is_synthetic === 'boolean' ? row.is_synthetic : undefined,
        payload:
          row.payload && typeof row.payload === 'object' && !Array.isArray(row.payload)
            ? (row.payload as Record<string, unknown>)
            : null,
      }))
  } catch (error) {
    if (error instanceof ApiError) throw error
    throw new ApiError(timeout.aborted ? 'requestTimeout' : 'networkError')
  }
}

const evaluationSchema = z.object({
  advisory_score: z.number().int().min(0).max(100).optional(),
  graph_checked: z.boolean(),
  graph_hop_count: z.number().int().nonnegative().optional(),
  baseline_median_paise: z.number().int().nonnegative().optional(),
  deviation_multiple: z.number().nonnegative().optional(),
  attempts_in_window: z.number().int().nonnegative().optional(),
  rolling_window_minutes: z.number().int().positive().optional(),
  structuring_suspected: z.boolean().optional(),
  purpose_cues: z.array(z.string()).optional(),
  transcript_coercion: z.boolean().optional(),
})

export type PaymentEvaluation = z.infer<typeof evaluationSchema>

export async function getPaymentRisk(
  token: string,
  id: string,
  signal?: AbortSignal,
): Promise<PaymentRiskExplanation | null> {
  const timeout = AbortSignal.timeout(5_000)
  try {
    const response = await fetch(`/api/v2${paymentPath(id)}/risk`, {
      headers: { Authorization: `Bearer ${token}` },
      cache: 'no-store',
      signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
    })
    if (!response.ok) return null
    const data = (await response.json().catch(() => undefined)) as Record<string, unknown> | undefined
    if (!data || data.payment_id !== id || typeof data.tier !== 'number') return null
    const evaluation = evaluationSchema.safeParse(data.evaluation)
    return {
      payment_id: id,
      risk_score: typeof data.risk_score === 'number' && Number.isFinite(data.risk_score) ? data.risk_score : undefined,
      evaluation: evaluation.success ? evaluation.data : undefined,
      tier: data.tier,
      is_hard_blocked: Boolean(data.is_hard_blocked),
      requires_guardian: Boolean(data.requires_guardian),
      requires_warning_ack: Boolean(data.requires_warning_ack),
      reasons: Array.isArray(data.reasons)
        ? data.reasons.filter((item): item is string => typeof item === 'string')
        : [],
    }
  } catch {
    return null
  }
}

export const payerAction = (token: string, id: string, action: 'warning/acknowledge' | 'cancel' | 'confirm') =>
  request('payer', token, `${paymentPath(id)}/${action}`, {
    id, body: action === 'confirm' ? { idempotency_key: `confirm:${id}` } : {},
  })

export const activateFallback = (token: string, id: string) =>
  request('payer', token, `${paymentPath(id)}/fallback/activate`, { id, body: {} })

export const verifyStepUp = (token: string, id: string, assertionToken = 'webauthn_local_stub_verified') =>
  request('payer', token, `${paymentPath(id)}/step-up/verify`, {
    id,
    body: { challenge_method: 'webauthn_stub', assertion_token: assertionToken },
  })

export const activateBackupGuardian = (token: string, id: string) =>
  request('payer', token, `${paymentPath(id)}/fallback/backup`, { id, body: {} })

export interface BackupGuardianEligibility {
  unavailable?: boolean
  eligible: boolean
  backupGuardianId: string | null
}

export async function getBackupGuardianEligibility(
  token: string,
  assignedGuardianId?: string | null,
  signal?: AbortSignal,
): Promise<BackupGuardianEligibility> {
  const timeout = AbortSignal.timeout(5_000)
  try {
    const response = await fetch('/api/v2/guardian/status', {
      headers: { Authorization: `Bearer ${token}` },
      cache: 'no-store',
      signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
    })
    if (response.status === 401) window.dispatchEvent(new CustomEvent(sessionExpired, { detail: token }))
    if (!response.ok) return { eligible: false, backupGuardianId: null, unavailable: true }
    const data = (await response.json().catch(() => undefined)) as Record<string, unknown> | undefined
    if (data?.has_backup_guardian === false) return { eligible: false, backupGuardianId: null }
    if (!data || data.has_backup_guardian !== true) {
      return { eligible: false, backupGuardianId: null, unavailable: true }
    }
    const backup = data.backup_enrollment
    if (!backup || typeof backup !== 'object' || Array.isArray(backup)) {
      return { eligible: false, backupGuardianId: null, unavailable: true }
    }
    const record = backup as Record<string, unknown>
    const status = typeof record.status === 'string' ? record.status : ''
    const backupId = typeof record.guardian_id === 'string' ? record.guardian_id : null
    if (status !== 'active' || !backupId) {
      return { eligible: false, backupGuardianId: null, unavailable: true }
    }
    if (assignedGuardianId && backupId === assignedGuardianId) {
      return { eligible: false, backupGuardianId: backupId }
    }
    return { eligible: true, backupGuardianId: backupId }
  } catch {
    return { eligible: false, backupGuardianId: null, unavailable: true }
  }
}

export interface V5PaymentAppeal {
  appeal_id: string
  payment_id: string
  payer_id: string
  status: 'OPEN' | 'APPROVED_RETRY_ELIGIBLE' | 'REJECTED'
  reason: string
  evidence_note?: string | null
  resolved_by_id?: string | null
  resolution_note?: string | null
  resolved_at?: string | null
  created_at: string
}

export async function listPaymentAppeals(token: string, id: string): Promise<V5PaymentAppeal[]> {
  const response = await fetch(`/api/v2${paymentPath(id)}/appeals`, {
    headers: { Authorization: `Bearer ${token}` },
    cache: 'no-store',
  })
  if (!response.ok) throw httpError(response.status)
  return (await response.json()) as V5PaymentAppeal[]
}

export async function createPaymentAppeal(
  token: string,
  id: string,
  payload: { reason: string; evidenceNote?: string },
): Promise<V5PaymentAppeal> {
  const response = await fetch(`/api/v2${paymentPath(id)}/appeals`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${token}` },
    body: JSON.stringify({
      reason: payload.reason.trim(),
      ...(payload.evidenceNote?.trim() ? { evidence_note: payload.evidenceNote.trim() } : {}),
    }),
  })
  if (!response.ok) throw httpError(response.status)
  return (await response.json()) as V5PaymentAppeal
}

export const retryPayment = (
  token: string,
  id: string,
  idempotencyKey?: string,
  purpose?: string,
) =>
  request('payer', token, `${paymentPath(id)}/retry`, {
    body: {
      idempotency_key: idempotencyKey?.trim() || `retry-${id}-${crypto.randomUUID()}`,
      ...(purpose?.trim() ? { purpose: purpose.trim() } : {}),
    },
  })

export const guardianDecision = (token: string, id: string, decision: 'approve' | 'reject') =>
  request('guardian', token, `${paymentPath(id)}/guardian/decision`, {
    id,
    body: isRealBackendMode() ? { approved: decision === 'approve' } : { decision },
  })

export interface WsTicketResponse {
  ticket: string
  expires_in_seconds: number
  expires_at: string
  single_use: boolean
}

export async function issueWsTicket(token: string): Promise<WsTicketResponse> {
  const response = await fetch('/api/v2/ws/ticket', {
    method: 'POST',
    headers: { Authorization: `Bearer ${token}` },
  })
  if (!response.ok) throw httpError(response.status)
  return (await response.json()) as WsTicketResponse
}

export interface NotificationOutboxItem {
  notification_id: string
  payment_id: string | null
  recipient_user_id: string
  recipient_role: string
  channel: string
  event_type: string
  payload: Record<string, unknown>
  status: string
  delivery_provider: string
  attempts: number
  created_at: string
  delivered_at: string | null
}

export async function listNotificationOutbox(token: string, limit = 20): Promise<NotificationOutboxItem[]> {
  if (!isRealBackendMode()) return []
  const response = await fetch(`/api/v2/notifications/outbox?limit=${encodeURIComponent(String(limit))}`, {
    headers: { Authorization: `Bearer ${token}` },
  })
  if (!response.ok) throw httpError(response.status)
  const data = (await response.json()) as { items?: NotificationOutboxItem[] }
  return data.items ?? []
}
