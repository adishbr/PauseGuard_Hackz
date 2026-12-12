import type { IncomingMessage, ServerResponse } from 'node:http'
import { createDemoAccounts } from './accounts.ts'
import { MockError, readBody, respond } from './http.ts'
import { demoAccountPath } from '../src/types/account.ts'
import { createHash, randomUUID } from 'node:crypto'
import { beneficiaries, purposes } from './scenarios.ts'
import { defaultReviewDuration, demoReviewDurationHeader, parseReviewDuration } from './reviewPreference.ts'
import type { ReviewDuration } from './reviewPreference.ts'
import { paymentStatuses, terminalStatuses } from '../src/types/payment.ts'
import type { CreatePayment, GuardianPayment, PayerPayment, Status, Tier } from '../src/types/payment.ts'
import { DEMO_RECIPIENT_DIRECTORY, resolveRecipientDisplayName } from '../src/utils/recipients.ts'

const API = '/api/v2'
const VALID_STATUSES = new Set<string>(paymentStatuses)
const STATUS_FILTER_GROUPS: Record<string, readonly Status[]> = {
  PENDING: [
    'CREATED',
    'AWAITING_WARNING',
    'AWAITING_STEP_UP',
    'AWAITING_GUARDIAN',
    'AWAITING_FALLBACK_REVIEW',
    'READY_TO_EXECUTE',
  ],
  IN_PROGRESS: [
    'CREATED',
    'AWAITING_WARNING',
    'AWAITING_STEP_UP',
    'AWAITING_GUARDIAN',
    'AWAITING_FALLBACK_REVIEW',
    'READY_TO_EXECUTE',
  ],
  ON_HOLD: ['AWAITING_WARNING', 'AWAITING_STEP_UP', 'AWAITING_GUARDIAN', 'AWAITING_FALLBACK_REVIEW'],
  STOPPED: ['REJECTED', 'CANCELLED', 'EXPIRED', 'FAILED'],
}

interface PaymentRecord {
  payment: PayerPayment
  input: CreatePayment
  payer: string
  guardian: string | null
  enrollmentId?: string
  reviewDuration?: ReviewDuration
  confirmationKey?: string
}

interface MockAuditEntry {
  seq: number
  paymentId: string
  payerId: string
  actorRole: string
  event: string
  fromStatus: Status | null
  toStatus: Status
  version: number
  timestamp: string
  prevHash: string
  hash: string
}

function hashAuditEntry(entry: Omit<MockAuditEntry, 'hash' | 'payerId'>): string {
  return createHash('sha256').update(JSON.stringify(entry)).digest('hex')
}

function transition(record: PaymentRecord, status: Status, nowIso: string) {
  record.payment.status = status
  record.payment.version += 1
  record.payment.updated_at = nowIso
  if (status === 'EXECUTED') {
    record.payment.confirmed_at = nowIso
    record.payment.debited_amount_paise = record.payment.amount_paise
  } else {
    record.payment.debited_amount_paise = 0
  }
  if (status === 'AWAITING_FALLBACK_REVIEW') {
    record.payment.fallback_activated_at = nowIso
  }
}

function guardianView(payment: PayerPayment): GuardianPayment {
  return {
    id: payment.id,
    status: payment.status,
    tier: payment.tier,
    guardian_deadline: payment.guardian_deadline,
    message: 'PauseGuard requested an independent safety review.',
  }
}

function classify(
  input: CreatePayment,
  hasPriorSettledRecipient: boolean,
): Pick<PayerPayment, 'status' | 'tier' | 'risk_score' | 'reason_codes'> {
  if (
    input.beneficiary_id === 'recipient_flagged' ||
    DEMO_RECIPIENT_DIRECTORY[input.beneficiary_id]?.category === 'flagged_entity'
  ) {
    return { status: 'REJECTED', tier: 3, risk_score: 100, reason_codes: [] }
  }
  const unfamiliar =
    input.beneficiary_id === 'supplier_new' ||
    (input.beneficiary_id !== 'merchant_familiar' && !hasPriorSettledRecipient)
  if (input.purpose === 'kyc_verification') {
    const reasons = ['RC_COERCION_PURPOSE']
    if (unfamiliar) reasons.unshift('RC_NEW_BENEFICIARY')
    if (input.amount_paise >= 5_500_000) reasons.push('RC_LARGE_DEVIATION')
    return { status: 'AWAITING_GUARDIAN', tier: 3, risk_score: 100, reason_codes: reasons }
  }
  if (unfamiliar) {
    return { status: 'AWAITING_WARNING', tier: 1, risk_score: 30, reason_codes: ['RC_NEW_BENEFICIARY'] }
  }
  return { status: 'READY_TO_EXECUTE', tier: 0, risk_score: 5, reason_codes: [] }
}

function validKey(value: unknown): value is string {
  return typeof value === 'string' && value.trim().length > 0 && value.length <= 128
}

interface SeedSpec {
  id: string
  payer: string
  beneficiary_id: string
  amount_paise: number
  purpose: string
  status: Status
  tier: Tier
  risk_score: number
  reason_codes: string[]
  created_at: string
}

const STANDALONE_SEED_RECORDS: readonly SeedSpec[] = [
  // Salaried persona (demo-salaried)
  {
    id: 'pg_demo_sl_0008',
    payer: 'demo-salaried',
    beneficiary_id: 'ben_demo_freshmart_groceries',
    amount_paise: 184_500,
    purpose: 'purchase',
    status: 'EXECUTED',
    tier: 0,
    risk_score: 5,
    reason_codes: [],
    created_at: '2026-11-08T14:20:00.000Z',
  },
  {
    id: 'pg_demo_sl_0007',
    payer: 'demo-salaried',
    beneficiary_id: 'ben_demo_bescom_utility',
    amount_paise: 245_000,
    purpose: 'purchase',
    status: 'EXECUTED',
    tier: 0,
    risk_score: 5,
    reason_codes: [],
    created_at: '2026-11-05T09:15:00.000Z',
  },
  {
    id: 'pg_demo_sl_0006',
    payer: 'demo-salaried',
    beneficiary_id: 'ben_demo_verification_desk_99',
    amount_paise: 3_500_000,
    purpose: 'kyc_verification',
    status: 'CANCELLED',
    tier: 3,
    risk_score: 85,
    reason_codes: ['RC_NEW_BENEFICIARY', 'RC_COERCION_PURPOSE'],
    created_at: '2026-11-02T17:42:00.000Z',
  },
  {
    id: 'pg_demo_sl_0005',
    payer: 'demo-salaried',
    beneficiary_id: 'ben_demo_elm_landlord',
    amount_paise: 2_200_000,
    purpose: 'purchase',
    status: 'EXECUTED',
    tier: 0,
    risk_score: 8,
    reason_codes: [],
    created_at: '2026-11-01T10:05:00.000Z',
  },
  {
    id: 'pg_demo_sl_0004',
    payer: 'demo-salaried',
    beneficiary_id: 'ben_demo_fiber_net',
    amount_paise: 119_900,
    purpose: 'purchase',
    status: 'EXECUTED',
    tier: 0,
    risk_score: 5,
    reason_codes: [],
    created_at: '2026-10-24T11:30:00.000Z',
  },
  {
    id: 'pg_demo_sl_0003',
    payer: 'demo-salaried',
    beneficiary_id: 'recipient_flagged',
    amount_paise: 950_000,
    purpose: 'purchase',
    status: 'REJECTED',
    tier: 3,
    risk_score: 100,
    reason_codes: ['RC_NEW_BENEFICIARY'],
    created_at: '2026-10-18T16:10:00.000Z',
  },
  {
    id: 'pg_demo_sl_0002',
    payer: 'demo-salaried',
    beneficiary_id: 'ben_demo_elm_landlord',
    amount_paise: 2_200_000,
    purpose: 'purchase',
    status: 'EXECUTED',
    tier: 0,
    risk_score: 5,
    reason_codes: [],
    created_at: '2026-10-01T10:02:00.000Z',
  },
  {
    id: 'pg_demo_sl_0001',
    payer: 'demo-salaried',
    beneficiary_id: 'ben_demo_freshmart_groceries',
    amount_paise: 162_000,
    purpose: 'purchase',
    status: 'EXECUTED',
    tier: 0,
    risk_score: 5,
    reason_codes: [],
    created_at: '2026-09-20T18:45:00.000Z',
  },
  // Student persona (demo-student)
  {
    id: 'pg_demo_st_0005',
    payer: 'demo-student',
    beneficiary_id: 'ben_demo_cedar_cafe',
    amount_paise: 18_500,
    purpose: 'purchase',
    status: 'EXECUTED',
    tier: 0,
    risk_score: 5,
    reason_codes: [],
    created_at: '2026-11-08T12:15:00.000Z',
  },
  {
    id: 'pg_demo_st_0004',
    payer: 'demo-student',
    beneficiary_id: 'ben_demo_namma_metro',
    amount_paise: 25_000,
    purpose: 'purchase',
    status: 'EXECUTED',
    tier: 0,
    risk_score: 5,
    reason_codes: [],
    created_at: '2026-11-06T08:30:00.000Z',
  },
  {
    id: 'pg_demo_st_0003',
    payer: 'demo-student',
    beneficiary_id: 'ben_demo_campus_mess',
    amount_paise: 12_000,
    purpose: 'purchase',
    status: 'EXECUTED',
    tier: 0,
    risk_score: 5,
    reason_codes: [],
    created_at: '2026-11-03T13:05:00.000Z',
  },
  {
    id: 'pg_demo_st_0002',
    payer: 'demo-student',
    beneficiary_id: 'ben_demo_verification_desk_99',
    amount_paise: 450_000,
    purpose: 'kyc_verification',
    status: 'CANCELLED',
    tier: 3,
    risk_score: 90,
    reason_codes: ['RC_NEW_BENEFICIARY', 'RC_COERCION_PURPOSE', 'RC_LARGE_DEVIATION'],
    created_at: '2026-10-28T19:20:00.000Z',
  },
  {
    id: 'pg_demo_st_0001',
    payer: 'demo-student',
    beneficiary_id: 'ben_demo_cedar_cafe',
    amount_paise: 14_000,
    purpose: 'purchase',
    status: 'EXECUTED',
    tier: 0,
    risk_score: 5,
    reason_codes: [],
    created_at: '2026-10-19T11:10:00.000Z',
  },
  // Small Business persona (demo-small-business)
  {
    id: 'pg_demo_sb_0004',
    payer: 'demo-small-business',
    beneficiary_id: 'ben_demo_kaveri_looms_supplier',
    amount_paise: 3_850_000,
    purpose: 'supplier_payment',
    status: 'EXECUTED',
    tier: 0,
    risk_score: 10,
    reason_codes: [],
    created_at: '2026-11-07T15:00:00.000Z',
  },
  {
    id: 'pg_demo_sb_0003',
    payer: 'demo-small-business',
    beneficiary_id: 'ben_demo_deccan_freight',
    amount_paise: 640_000,
    purpose: 'supplier_payment',
    status: 'EXECUTED',
    tier: 0,
    risk_score: 5,
    reason_codes: [],
    created_at: '2026-11-01T11:45:00.000Z',
  },
  {
    id: 'pg_demo_sb_0002',
    payer: 'demo-small-business',
    beneficiary_id: 'ben_demo_indigo_dyes',
    amount_paise: 1_920_000,
    purpose: 'supplier_payment',
    status: 'FAILED',
    tier: 0,
    risk_score: 5,
    reason_codes: [],
    created_at: '2026-10-22T16:30:00.000Z',
  },
  {
    id: 'pg_demo_sb_0001',
    payer: 'demo-small-business',
    beneficiary_id: 'ben_demo_kaveri_looms_supplier',
    amount_paise: 3_600_000,
    purpose: 'supplier_payment',
    status: 'EXECUTED',
    tier: 0,
    risk_score: 5,
    reason_codes: [],
    created_at: '2026-10-08T10:20:00.000Z',
  },
  // Ordinary Personal persona (demo-ordinary-personal)
  {
    id: 'pg_demo_op_0003',
    payer: 'demo-ordinary-personal',
    beneficiary_id: 'ben_demo_nilgiris_mart',
    amount_paise: 94_000,
    purpose: 'purchase',
    status: 'EXECUTED',
    tier: 0,
    risk_score: 5,
    reason_codes: [],
    created_at: '2026-11-07T18:10:00.000Z',
  },
  {
    id: 'pg_demo_op_0002',
    payer: 'demo-ordinary-personal',
    beneficiary_id: 'ben_demo_udupi_darshini',
    amount_paise: 32_500,
    purpose: 'purchase',
    status: 'EXECUTED',
    tier: 0,
    risk_score: 5,
    reason_codes: [],
    created_at: '2026-11-02T09:05:00.000Z',
  },
  {
    id: 'pg_demo_op_0001',
    payer: 'demo-ordinary-personal',
    beneficiary_id: 'ben_demo_family_sister',
    amount_paise: 500_000,
    purpose: 'purchase',
    status: 'EXECUTED',
    tier: 0,
    risk_score: 5,
    reason_codes: [],
    created_at: '2026-10-15T14:00:00.000Z',
  },
  // Standard sample payer (demo-payer / Asha Demo)
  {
    id: 'pg_demo_pr_0004',
    payer: 'demo-payer',
    beneficiary_id: 'merchant_familiar',
    amount_paise: 42_500,
    purpose: 'purchase',
    status: 'EXECUTED',
    tier: 0,
    risk_score: 5,
    reason_codes: [],
    created_at: '2026-11-08T11:20:00.000Z',
  },
  {
    id: 'pg_demo_pr_0003',
    payer: 'demo-payer',
    beneficiary_id: 'merchant_familiar',
    amount_paise: 28_000,
    purpose: 'purchase',
    status: 'EXECUTED',
    tier: 0,
    risk_score: 5,
    reason_codes: [],
    created_at: '2026-11-04T09:40:00.000Z',
  },
  {
    id: 'pg_demo_pr_0002',
    payer: 'demo-payer',
    beneficiary_id: 'supplier_new',
    amount_paise: 620_000,
    purpose: 'supplier_payment',
    status: 'CANCELLED',
    tier: 1,
    risk_score: 30,
    reason_codes: ['RC_NEW_BENEFICIARY'],
    created_at: '2026-10-29T16:15:00.000Z',
  },
  {
    id: 'pg_demo_pr_0001',
    payer: 'demo-payer',
    beneficiary_id: 'recipient_flagged',
    amount_paise: 850_000,
    purpose: 'purchase',
    status: 'REJECTED',
    tier: 3,
    risk_score: 100,
    reason_codes: [],
    created_at: '2026-10-21T13:50:00.000Z',
  },
]

function parseStatusFilter(raw: string | null): Set<Status> | null {
  if (!raw || !raw.trim()) return null
  const resolved = new Set<Status>()
  for (const part of raw.split(',')) {
    const token = part.trim().toUpperCase()
    if (!token) continue
    if (Object.hasOwn(STATUS_FILTER_GROUPS, token)) {
      for (const s of STATUS_FILTER_GROUPS[token] ?? []) resolved.add(s)
    } else if (VALID_STATUSES.has(token)) {
      resolved.add(token as Status)
    } else {
      throw new MockError(422, `Unsupported payment status filter: ${token}`)
    }
  }
  return resolved.size > 0 ? resolved : null
}

function parseDateBound(raw: string | null, endOfDay: boolean, label: string): number | null {
  if (!raw || !raw.trim()) return null
  const text = raw.trim()
  if (/^\d{4}-\d{2}-\d{2}$/.test(text)) {
    const ms = Date.parse(`${text}T${endOfDay ? '23:59:59.999Z' : '00:00:00.000Z'}`)
    if (!Number.isFinite(ms)) throw new MockError(422, `Invalid ${label} date.`)
    return ms
  }
  const ms = Date.parse(text)
  if (!Number.isFinite(ms)) throw new MockError(422, `Invalid ${label} timestamp.`)
  return ms
}

function sortNewestFirst(a: PayerPayment, b: PayerPayment): number {
  const timeA = a.created_at ? Date.parse(a.created_at) : 0
  const timeB = b.created_at ? Date.parse(b.created_at) : 0
  if (timeA !== timeB) return timeB - timeA
  return b.id.localeCompare(a.id)
}

const STARTING_BALANCES: Record<string, number> = {
  'demo-student': 2_500_000,
  'demo-salaried': 25_000_000,
  'demo-small-business': 250_000_000,
  'demo-ordinary-personal': 20_000_000,
  'demo-cold-start': 100_000_000,
  'demo-payer': 100_000_000,
}
const DEFAULT_MOCK_BALANCE_PAISE = 100_000_000

export function createMockApi(clock: () => number = Date.now) {
  const accounts = createDemoAccounts(clock)
  const payments = new Map<string, PaymentRecord>()
  const creations = new Map<string, PaymentRecord>()
  const auditLog: MockAuditEntry[] = []

  for (const seed of STANDALONE_SEED_RECORDS) {
    const confirmedIso =
      seed.status === 'EXECUTED'
        ? new Date(Date.parse(seed.created_at) + 12_000).toISOString()
        : null
    const seededPayment: PayerPayment = {
      id: seed.id,
      status: seed.status,
      tier: seed.tier,
      guardian_deadline: null,
      amount_paise: seed.amount_paise,
      beneficiary_id: seed.beneficiary_id,
      beneficiary_display_name: resolveRecipientDisplayName(seed.beneficiary_id),
      purpose: seed.purpose,
      direction: 'SENT',
      risk_score: seed.risk_score,
      reason_codes: [...seed.reason_codes],
      version: seed.status === 'EXECUTED' ? 2 : 1,
      created_at: seed.created_at,
      updated_at: confirmedIso ?? seed.created_at,
      confirmed_at: confirmedIso,
      debited_amount_paise: seed.status === 'EXECUTED' ? seed.amount_paise : 0,
      is_synthetic: true,
      provenance: 'synthetic_90d_history_seed',
    }
    payments.set(seed.id, {
      payment: seededPayment,
      input: {
        beneficiary_id: seed.beneficiary_id,
        amount_paise: seed.amount_paise,
        purpose: seed.purpose,
        idempotency_key: `idem_${seed.id}`,
      },
      payer: seed.payer,
      guardian: null,
    })
  }

  const razorpayOrders = new Map<string, {
    id: string
    razorpay_order_id: string
    admin_id: string
    amount_paise: number
    currency: string
    status: string
    receipt: string | null
    key_id: string
    created_at: string
    payments: Array<{
      id: string
      status: string
      amount_paise: number
      method: string
      verified_at: string
    }>
  }>()
  const razorpayIdempotency = new Map<string, {
    callerId: string
    hash: string
    response: Record<string, unknown>
  }>()

  function recordAudit(record: PaymentRecord, actorRole: string, event: string, fromStatus: Status | null) {
    const seq = auditLog.length + 1
    const prevHash = auditLog.at(-1)?.hash ?? 'GENESIS'
    const base = {
      seq,
      paymentId: record.payment.id,
      actorRole,
      event,
      fromStatus,
      toStatus: record.payment.status,
      version: record.payment.version,
      timestamp: new Date(clock()).toISOString(),
      prevHash,
    }
    auditLog.push({ ...base, payerId: record.payer, hash: hashAuditEntry(base) })
  }

  function verifyAuditChain() {
    let expectedPrev = 'GENESIS'
    for (const entry of auditLog) {
      const { hash, payerId: _payerId, ...base } = entry
      if (entry.prevHash !== expectedPrev || hashAuditEntry(base) !== hash) {
        return { valid: false, total_events: auditLog.length, head_hash: auditLog.at(-1)?.hash ?? 'GENESIS', checked_at: new Date(clock()).toISOString() }
      }
      expectedPrev = hash
    }
    return { valid: true, total_events: auditLog.length, head_hash: expectedPrev, checked_at: new Date(clock()).toISOString() }
  }

  function assigned(record: PaymentRecord) {
    return accounts.isEnrolled(record.enrollmentId, record.payer, record.guardian)
  }

  function expire(record: PaymentRecord) {
    const { status, guardian_deadline } = record.payment
    if (status === 'AWAITING_GUARDIAN' && (!assigned(record) || (guardian_deadline && clock() >= Date.parse(guardian_deadline)))) {
      transition(record, 'AWAITING_FALLBACK_REVIEW', new Date(clock()).toISOString())
      recordAudit(record, 'system', 'GUARDIAN_WINDOW_EXPIRED', status)
    }
  }

  return (request: IncomingMessage, response: ServerResponse, next: () => void) => {
    const url = new URL(request.url ?? '/', 'http://localhost')
    const path = url.pathname
    if (!path.startsWith(`${API}/`) && !path.startsWith(`${demoAccountPath}/`)) return next()

    function snapshot(record: PaymentRecord, role: string) {
      if (record.payment.status === 'AWAITING_GUARDIAN' && record.reviewDuration) {
        response.setHeader(demoReviewDurationHeader, record.reviewDuration)
      }
      return role === 'guardian' ? guardianView(record.payment) : record.payment
    }

    async function handle() {
      const route = path.slice(API.length)
      const method = request.method
      if (method === 'GET' && route === '/health') return { status: 'ok', mode: 'mock' }
      if (path.startsWith(`${demoAccountPath}/`)) {
        const demoRoute = path.slice(demoAccountPath.length)
        if (demoRoute === '/admin/test-payer' && method === 'POST') {
          const { profile: actor } = accounts.authenticate(request.headers.authorization)
          if (actor.role !== 'admin') throw new MockError(403, 'Admin authorization required.')
          const body = await readBody(request).catch(() => ({} as Record<string, unknown>))
          const safeLock = typeof body.safeLock === 'boolean' ? body.safeLock : undefined
          return accounts.issueSyntheticPayerSession(actor, safeLock)
        }
        if (demoRoute === '/admin/audit' && method === 'GET') {
          const { profile: actor } = accounts.authenticate(request.headers.authorization)
          if (actor.role !== 'admin') throw new MockError(403, 'Admin authorization required.')
          const filterId = url.searchParams.get('paymentId')
          const syntheticPayments = [...payments.values()]
            .filter((record) => record.payer === accounts.syntheticPayerId && (!filterId || record.payment.id === filterId))
            .map((record) => {
              expire(record)
              return record.payment
            })
            .reverse()
          const events = auditLog
            .filter((entry) => entry.payerId === accounts.syntheticPayerId && (!filterId || entry.paymentId === filterId))
            .map(({ payerId: _payerId, ...rest }) => rest)
          return { payments: syntheticPayments, events }
        }
        if (demoRoute !== '/reviews' || method !== 'GET') return accounts.handle(demoRoute, request)
        const { profile } = accounts.authenticate(request.headers.authorization)
        if (profile.role !== 'guardian') throw new MockError(403, 'Only a guardian can open review alerts.')
        const hint = url.searchParams.get('reference')
        const found = [...payments.values()].reverse().find((record) => {
          if (record.guardian !== profile.id || (profile.sample && record.payment.id !== hint)) return false
          expire(record)
          return assigned(record) && record.payment.status === 'AWAITING_GUARDIAN'
        })
        return { id: found?.payment.id ?? null }
      }
      const { profile: actor } = accounts.authenticate(request.headers.authorization)

      if (method === 'GET' && route === '/audit/verify') {
        if (actor.role !== 'admin') throw new MockError(403, 'Admin authorization required.')
        return verifyAuditChain()
      }

      if (method === 'GET' && route === '/account/balance') {
        if (actor.role !== 'payer') throw new MockError(403, 'Only payers hold a mock balance.')
        const starting = STARTING_BALANCES[actor.id] ?? DEFAULT_MOCK_BALANCE_PAISE
        let settledDebits = 0
        let ledgerCount = 0
        for (const rec of payments.values()) {
          if (rec.payer === actor.id && rec.payment.status === 'EXECUTED') {
            settledDebits += rec.payment.amount_paise
            ledgerCount += 1
          }
        }
        return {
          user_id: actor.id,
          balance_paise: Math.max(0, starting - settledDebits),
          currency: 'INR',
          ledger_entries_count: ledgerCount,
        }
      }

      if (method === 'GET' && route === '/guardian/status') {
        if (actor.role === 'payer') {
          const enrollment = accounts.currentEnrollment(actor.id)
          return {
            has_guardian: Boolean(enrollment),
            enrollment: enrollment
              ? {
                  enrollment_id: enrollment.id,
                  payer_id: actor.id,
                  guardian_id: enrollment.guardianId ?? '',
                  relationship: enrollment.relationship,
                  notification_channel: 'in_app',
                  status: 'active',
                  enrolled_at: new Date(clock()).toISOString(),
                }
              : null,
            has_backup_guardian: false,
            backup_enrollment: null,
            guarded_payers: [],
          }
        }
        return {
          has_guardian: false,
          enrollment: null,
          has_backup_guardian: false,
          backup_enrollment: null,
          guarded_payers: [],
        }
      }

      if (route.startsWith('/sandbox/razorpay')) {
        if (actor.role !== 'admin') throw new MockError(403, 'Forbidden: Operation requires admin role')
        if (method === 'GET' && route === '/sandbox/razorpay/config') {
          return {
            enabled: true,
            mode: 'test',
            key_id: 'rzp_test_mock_sandbox_key',
          }
        }
        if (method === 'POST' && route === '/sandbox/razorpay/orders') {
          const body = await readBody(request)
          const amount_paise = body.amount_paise
          const currency = typeof body.currency === 'string' ? body.currency : 'INR'
          if (typeof amount_paise !== 'number' || !Number.isSafeInteger(amount_paise) || amount_paise <= 0) {
            throw new MockError(422, 'amount_paise must be a strictly positive integer.')
          }
          if (currency !== 'INR') {
            throw new MockError(422, 'currency must strictly be INR.')
          }
          const headerIdem = request.headers['idempotency-key'] ?? request.headers['x-idempotency-key']
          const rawIdem = Array.isArray(headerIdem) ? headerIdem[0] : headerIdem
          const effectiveKey = (typeof rawIdem === 'string' && rawIdem.trim())
            ? rawIdem.trim()
            : (typeof body.idempotency_key === 'string' && body.idempotency_key.trim() ? body.idempotency_key.trim() : null)
          const receipt = typeof body.receipt === 'string' && body.receipt.trim() ? body.receipt.trim() : null
          const notes = (body.notes && typeof body.notes === 'object' && !Array.isArray(body.notes)) ? body.notes : {}
          const reqHash = JSON.stringify({ amount_paise, currency, receipt, notes })
          if (effectiveKey) {
            const cached = razorpayIdempotency.get(effectiveKey)
            if (cached) {
              if (cached.callerId !== actor.id || cached.hash !== reqHash) {
                throw new MockError(409, 'Idempotency key reused with conflicting request parameters')
              }
              return cached.response
            }
          }
          const order_id = `order_${randomUUID().replace(/-/g, '').slice(0, 14)}`
          const internal_id = `rzp_ord_${randomUUID().replace(/-/g, '').slice(0, 12)}`
          const created_at = new Date(clock()).toISOString()
          const orderRecord = {
            id: internal_id,
            razorpay_order_id: order_id,
            admin_id: actor.id,
            amount_paise,
            currency: 'INR',
            status: 'created',
            receipt,
            key_id: 'rzp_test_mock_sandbox_key',
            created_at,
            payments: [],
          }
          razorpayOrders.set(order_id, orderRecord)
          razorpayOrders.set(internal_id, orderRecord)
          const responsePayload = {
            id: internal_id,
            razorpay_order_id: order_id,
            amount_paise,
            currency: 'INR',
            status: 'created',
            receipt,
            key_id: 'rzp_test_mock_sandbox_key',
            created_at,
          }
          if (effectiveKey) {
            razorpayIdempotency.set(effectiveKey, { callerId: actor.id, hash: reqHash, response: responsePayload })
          }
          return responsePayload
        }
        if (method === 'POST' && route === '/sandbox/razorpay/verify') {
          const body = await readBody(request)
          const rzpOrderId = typeof body.razorpay_order_id === 'string' ? body.razorpay_order_id : ''
          const rzpPaymentId = typeof body.razorpay_payment_id === 'string' ? body.razorpay_payment_id : ''
          const rzpSignature = typeof body.razorpay_signature === 'string' ? body.razorpay_signature : ''
          if (!rzpOrderId || !rzpPaymentId || !/^[a-fA-F0-9]{64}$/.test(rzpSignature) || /^0{64}$/.test(rzpSignature)) {
            throw new MockError(400, 'Invalid payment signature; authenticity verification failed')
          }
          const stored = razorpayOrders.get(rzpOrderId)
          if (!stored) {
            throw new MockError(404, `No matching order found for Razorpay order ID ${rzpOrderId}`)
          }
          if (stored.admin_id !== actor.id) {
            throw new MockError(403, 'Unauthorized: Admin does not own this merchant order')
          }
          const verified_at = new Date(clock()).toISOString()
          stored.status = 'paid'
          const existingPay = stored.payments.find((p) => p.id === rzpPaymentId)
          if (!existingPay) {
            stored.payments.push({
              id: rzpPaymentId,
              status: 'captured',
              amount_paise: stored.amount_paise,
              method: 'upi',
              verified_at,
            })
          }
          return {
            verified: true,
            status: 'paid',
            order_id: stored.id,
            razorpay_order_id: stored.razorpay_order_id,
            razorpay_payment_id: rzpPaymentId,
            amount_paise: stored.amount_paise,
            currency: stored.currency,
            reconciled_with_provider: true,
            verified_at,
          }
        }
        if (method === 'GET' && route.startsWith('/sandbox/razorpay/orders/')) {
          const orderId = decodeURIComponent(route.slice('/sandbox/razorpay/orders/'.length))
          const stored = razorpayOrders.get(orderId)
          if (!stored) throw new MockError(404, 'Order not found')
          if (stored.admin_id !== actor.id) {
            throw new MockError(403, 'Unauthorized: Admin does not own this merchant order')
          }
          return { ...stored, payments: [...stored.payments] }
        }
      }

      if (method === 'GET' && route === '/payments') {
        const rawLimit = Number(url.searchParams.get('limit') ?? '20')
        const rawOffset = Number(url.searchParams.get('offset') ?? '0')
        const limit = Math.min(Math.max(1, Number.isFinite(rawLimit) ? Math.trunc(rawLimit) : 20), 100)
        const offset = Math.max(0, Number.isFinite(rawOffset) ? Math.trunc(rawOffset) : 0)

        const qParam = url.searchParams.get('q')?.trim().toLowerCase() || null
        const statusSet = parseStatusFilter(url.searchParams.get('status'))
        const benParam = url.searchParams.get('beneficiary_id')?.trim() || null
        const settledOnly = url.searchParams.get('settled_only') === 'true'
        const beforeRaw = url.searchParams.get('before')
        const beforeMs = beforeRaw && beforeRaw.trim() ? Date.parse(beforeRaw.trim()) : null
        if (beforeMs !== null && !Number.isFinite(beforeMs)) {
          throw new MockError(422, 'Invalid before timestamp.')
        }
        const dateFromMs = parseDateBound(url.searchParams.get('date_from'), false, 'date_from')
        const dateToMs = parseDateBound(url.searchParams.get('date_to'), true, 'date_to')
        if (dateFromMs !== null && dateToMs !== null && dateFromMs > dateToMs) {
          throw new MockError(422, 'date_from cannot be after date_to.')
        }
        const hasPayerFilters = Boolean(
          qParam || statusSet || benParam || settledOnly || beforeMs !== null || dateFromMs !== null || dateToMs !== null,
        )

        if (actor.role === 'payer') {
          const matched: PayerPayment[] = []
          for (const rec of payments.values()) {
            if (rec.payer !== actor.id) continue
            expire(rec)
            const p = rec.payment
            if (settledOnly && p.status !== 'EXECUTED') continue
            if (statusSet && !statusSet.has(p.status)) continue
            if (benParam && p.beneficiary_id !== benParam) continue
            const createdMs = p.created_at ? Date.parse(p.created_at) : null
            if (beforeMs !== null && (createdMs === null || !(createdMs < beforeMs))) continue
            if (dateFromMs !== null && (createdMs === null || createdMs < dateFromMs)) continue
            if (dateToMs !== null && (createdMs === null || createdMs > dateToMs)) continue
            if (qParam) {
              const display = resolveRecipientDisplayName(p.beneficiary_id, p.beneficiary_display_name)
              const haystack = `${p.id} ${p.beneficiary_id} ${display} ${p.purpose}`.toLowerCase()
              if (!haystack.includes(qParam)) continue
            }
            matched.push(p)
          }
          matched.sort(sortNewestFirst)
          const page = matched.slice(offset, offset + limit)
          response.setHeader('X-Total-Count', String(matched.length))
          response.setHeader('X-Has-More', offset + page.length < matched.length ? 'true' : 'false')
          return page
        }

        if (actor.role === 'guardian') {
          if (hasPayerFilters) {
            throw new MockError(403, 'Guardians cannot apply payer history filters.')
          }
          const assignedList: PayerPayment[] = []
          for (const rec of payments.values()) {
            if (rec.guardian !== actor.id || !assigned(rec)) continue
            expire(rec)
            assignedList.push(rec.payment)
          }
          assignedList.sort(sortNewestFirst)
          const page = assignedList.slice(offset, offset + limit).map(guardianView)
          response.setHeader('X-Total-Count', String(assignedList.length))
          response.setHeader('X-Has-More', offset + page.length < assignedList.length ? 'true' : 'false')
          return page
        }

        throw new MockError(403, 'This demo role cannot access payment history.')
      }

      if (method === 'POST' && route === '/payments') {
        if (actor.role !== 'payer') throw new MockError(403, 'This demo role cannot start payments.')
        const body = await readBody(request)
        const { profile: payer } = accounts.authenticate(request.headers.authorization)
        const { beneficiary_id, purpose, amount_paise, idempotency_key } = body
        const knownRecipient =
          typeof beneficiary_id === 'string' &&
          (Object.hasOwn(beneficiaries, beneficiary_id) || Object.hasOwn(DEMO_RECIPIENT_DIRECTORY, beneficiary_id))
        if (!knownRecipient ||
            typeof purpose !== 'string' || !Object.hasOwn(purposes, purpose) ||
            typeof amount_paise !== 'number' || !Number.isSafeInteger(amount_paise) || amount_paise <= 0 ||
            !validKey(idempotency_key)) {
          throw new MockError(422, 'Enter a positive amount and choose a demo recipient and purpose.')
        }
        const input = { beneficiary_id, purpose, amount_paise, idempotency_key }
        const key = `${actor.id}:${idempotency_key}`
        const existing = creations.get(key)
        if (existing) {
          if (JSON.stringify(existing.input) !== JSON.stringify(input)) {
            throw new MockError(409, 'This payment reference already belongs to another request.')
          }
          expire(existing)
          return snapshot(existing, actor.role)
        }
        // The demo adapter supplies a preference; the fixture owns deadline creation.
        const durationHint = request.headers[demoReviewDurationHeader]
        const requestedDuration = durationHint === undefined ? defaultReviewDuration : parseReviewDuration(durationHint)
        if (!requestedDuration) throw new MockError(422, 'Choose 30, 45, or 60 seconds for guardian review.')
        const nowMs = clock()
        const nowIso = new Date(nowMs).toISOString()
        const hasPriorSettledRecipient = [...payments.values()].some(
          (rec) =>
            rec.payer === actor.id &&
            rec.payment.beneficiary_id === beneficiary_id &&
            rec.payment.status === 'EXECUTED' &&
            Boolean(rec.payment.created_at && Date.parse(rec.payment.created_at) < nowMs),
        )
        const outcome = payer.safeLock
          ? ({ status: 'REJECTED', tier: 3, risk_score: 100, reason_codes: [] } as const)
          : classify(input, hasPriorSettledRecipient)
        const enrollment = outcome.status === 'AWAITING_GUARDIAN' ? accounts.currentEnrollment(actor.id) : undefined
        const reviewDuration = enrollment ? requestedDuration : undefined
        const status = outcome.status === 'AWAITING_GUARDIAN' && !enrollment ? 'AWAITING_FALLBACK_REVIEW' : outcome.status
        const reasonCodes = [...outcome.reason_codes]
        if (status !== 'REJECTED' && payer.thresholdPaise !== null && amount_paise >= payer.thresholdPaise) {
          reasonCodes.push('RC_CUSTOMER_ALERT_PREFERENCE')
        }
        const payment: PayerPayment = {
          id: `pg_${randomUUID()}`,
          ...outcome,
          status,
          reason_codes: reasonCodes,
          beneficiary_id,
          beneficiary_display_name: resolveRecipientDisplayName(beneficiary_id),
          amount_paise,
          purpose,
          direction: 'SENT',
          version: 1,
          guardian_deadline: reviewDuration ? new Date(nowMs + reviewDuration * 1_000).toISOString() : null,
          created_at: nowIso,
          updated_at: nowIso,
          confirmed_at: null,
          debited_amount_paise: 0,
          is_synthetic: true,
          provenance: 'live_mock_session',
        }
        const record = {
          payment, input, payer: actor.id, guardian: enrollment?.guardianId ?? null, enrollmentId: enrollment?.id, reviewDuration,
        }
        payments.set(payment.id, record)
        creations.set(key, record)
        recordAudit(record, actor.role, payer.safeLock ? 'PAYMENT_BLOCKED_SAFELOCK' : 'PAYMENT_CREATED', 'CREATED')
        return snapshot(record, actor.role)
      }

      const [, resource, id, ...segments] = route.split('/')
      const action = segments.join('/')
      if (resource !== 'payments' || !id) throw new MockError(404, 'This route is unavailable in the demo.')
      const record = payments.get(id)
      if (!record || (actor.id !== record.payer && (actor.id !== record.guardian || !assigned(record)))) {
        throw new MockError(404, 'This payment is unavailable for this demo account.')
      }
      const { payment } = record
      if (method === 'GET' && !action) {
        expire(record)
        return snapshot(record, actor.role)
      }
      if (method === 'GET' && action === 'guardian-review') {
        if (actor.role !== 'guardian' || actor.id !== record.guardian || !assigned(record)) {
          throw new MockError(403, 'Assigned Guardian access required')
        }
        return {
          payment_id: payment.id, amount_paise: payment.amount_paise,
          purpose: payment.purpose, risk_score: payment.risk_score,
          reason_codes: payment.reason_codes, evaluation: null,
        }
      }
      if (method === 'GET' && action === 'events') {
        expire(record)
        if (actor.role === 'guardian') {
          return [
            {
              event_type: 'SECURITY_REVIEW_REQUESTED',
              payment_id: payment.id,
              status: payment.status,
              timestamp: payment.created_at ?? null,
              redacted: true,
            },
          ]
        }
        if (payment.provenance === 'synthetic_90d_history_seed') {
          const seededEvents = [
            {
              event_type: 'SYNTHETIC_HISTORY_IMPORTED',
              payment_id: payment.id,
              status: payment.status,
              timestamp: payment.created_at ?? null,
              created_at: payment.created_at ?? null,
              is_synthetic: true,
              provenance: payment.provenance,
            },
          ]
          if (payment.status === 'EXECUTED' && payment.confirmed_at) {
            seededEvents.push({
              event_type: 'SYNTHETIC_SETTLEMENT_RECORDED',
              payment_id: payment.id,
              status: 'EXECUTED',
              timestamp: payment.confirmed_at,
              created_at: payment.confirmed_at,
              is_synthetic: true,
              provenance: payment.provenance,
            })
          }
          return seededEvents
        }
        return auditLog
          .filter((entry) => entry.paymentId === payment.id)
          .map((entry) => ({
            append_seq: entry.seq,
            event_type: entry.event,
            payment_id: entry.paymentId,
            actor_role: entry.actorRole,
            status: entry.toStatus,
            timestamp: entry.timestamp,
            created_at: entry.timestamp,
            is_synthetic: true,
            provenance: payment.provenance ?? 'live_mock_session',
          }))
      }
      if (method === 'GET' && action === 'risk') {
        expire(record)
        if (actor.role === 'guardian') {
          return {
            payment_id: payment.id,
            tier: payment.tier,
            is_hard_blocked: false,
            requires_guardian: payment.tier === 3,
            requires_warning_ack: false,
            reasons: ['Transaction flagged for secondary security review'],
          }
        }
        return {
          payment_id: payment.id,
          tier: payment.tier,
          is_hard_blocked: payment.status === 'REJECTED',
          requires_guardian: payment.tier === 3,
          requires_warning_ack: payment.tier === 1,
          risk_score: payment.risk_score,
          reasons: payment.reason_codes.length > 0 ? payment.reason_codes : [],
        }
      }
      if (method !== 'POST') throw new MockError(405, 'This method is unavailable for the payment.')
      if (action === 'guardian/decision') {
        if (actor.id !== record.guardian) throw new MockError(403, 'Only the assigned guardian can review.')
        const { decision } = await readBody(request)
        accounts.authenticate(request.headers.authorization)
        if (!assigned(record)) throw new MockError(404, 'This payment is unavailable for this demo account.')
        expire(record)
        if (payment.status !== 'AWAITING_GUARDIAN') {
          throw new MockError(409, 'This guardian review has closed. Refresh its status.')
        }
        if (decision !== 'approve' && decision !== 'reject') throw new MockError(422, 'Choose a review decision.')
        const previous = payment.status
        const nowIso = new Date(clock()).toISOString()
        transition(record, decision === 'approve' ? 'READY_TO_EXECUTE' : 'REJECTED', nowIso)
        payment.decision_recorded_at = nowIso
        recordAudit(record, actor.role, decision === 'approve' ? 'GUARDIAN_APPROVED' : 'GUARDIAN_REJECTED', previous)
        return guardianView(payment)
      }
      if (actor.id !== record.payer) throw new MockError(403, 'Only the payer can take this action.')
      if (action === 'confirm') {
        const { idempotency_key } = await readBody(request)
        const { profile: payer } = accounts.authenticate(request.headers.authorization)
        if (!validKey(idempotency_key)) throw new MockError(422, 'A confirmation key is required.')
        if (payment.status === 'EXECUTED' && idempotency_key === record.confirmationKey) return payment
        if (payment.status !== 'READY_TO_EXECUTE') throw new MockError(409, 'This payment is unavailable for confirmation.')
        const nowIso = new Date(clock()).toISOString()
        if (payer.safeLock || (record.enrollmentId && !assigned(record))) {
          const previous = payment.status
          transition(record, 'REJECTED', nowIso)
          recordAudit(record, actor.role, 'CONFIRM_REJECTED_SAFELOCK_OR_REVOKE', previous)
          return payment
        }
        const starting = STARTING_BALANCES[actor.id] ?? DEFAULT_MOCK_BALANCE_PAISE
        let settledDebits = 0
        for (const rec of payments.values()) {
          if (rec.payer === actor.id && rec.payment.status === 'EXECUTED') {
            settledDebits += rec.payment.amount_paise
          }
        }
        if (starting - settledDebits < payment.amount_paise) {
          throw new MockError(400, 'Insufficient mock account balance for payment execution')
        }
        record.confirmationKey = idempotency_key
        const previous = payment.status
        transition(record, 'EXECUTED', nowIso)
        recordAudit(record, actor.role, 'PAYMENT_CONFIRMED_EXECUTED', previous)
        return payment
      }
      expire(record)
      if (action === 'warning/acknowledge' && payment.status === 'AWAITING_WARNING') {
        const previous = payment.status
        transition(record, 'READY_TO_EXECUTE', new Date(clock()).toISOString())
        recordAudit(record, actor.role, 'WARNING_ACKNOWLEDGED', previous)
        return payment
      }
      if (action === 'fallback/activate' && payment.status === 'AWAITING_FALLBACK_REVIEW') return payment
      if (action === 'fallback/backup') {
        throw new MockError(409, 'No active backup guardian enrolled for payer')
      }
      if (action === 'retry') {
        const body = await readBody(request)
        const { profile: payer } = accounts.authenticate(request.headers.authorization)
        const { idempotency_key, purpose: nextPurpose } = body
        if (!validKey(idempotency_key)) {
          throw new MockError(422, 'A retry idempotency key is required.')
        }
        if (
          payment.status !== 'AWAITING_FALLBACK_REVIEW' &&
          payment.status !== 'FAILED' &&
          payment.status !== 'EXPIRED' &&
          payment.status !== 'CANCELLED'
        ) {
          throw new MockError(409, `Cannot retry payment in status ${payment.status}`)
        }
        const effectivePurpose =
          typeof nextPurpose === 'string' && nextPurpose.trim() && Object.hasOwn(purposes, nextPurpose.trim())
            ? nextPurpose.trim()
            : payment.purpose
        const input: CreatePayment = {
          beneficiary_id: payment.beneficiary_id,
          amount_paise: payment.amount_paise,
          purpose: effectivePurpose,
          idempotency_key,
        }
        const key = `${actor.id}:${idempotency_key}`
        const existing = creations.get(key)
        if (existing) {
          if (
            JSON.stringify(existing.input) !== JSON.stringify(input) ||
            existing.payment.parent_payment_id !== payment.id
          ) {
            throw new MockError(409, 'This retry key already belongs to another request.')
          }
          expire(existing)
          return snapshot(existing, actor.role)
        }
        const durationHint = request.headers[demoReviewDurationHeader]
        const requestedDuration = durationHint === undefined ? defaultReviewDuration : parseReviewDuration(durationHint)
        if (!requestedDuration) throw new MockError(422, 'Choose 30, 45, or 60 seconds for guardian review.')
        const nowMs = clock()
        const nowIso = new Date(nowMs).toISOString()
        const hasPriorSettledRecipient = [...payments.values()].some(
          (rec) =>
            rec.payer === actor.id &&
            rec.payment.beneficiary_id === input.beneficiary_id &&
            rec.payment.status === 'EXECUTED' &&
            Boolean(rec.payment.created_at && Date.parse(rec.payment.created_at) < nowMs),
        )
        const outcome = payer.safeLock
          ? ({ status: 'REJECTED', tier: 3, risk_score: 100, reason_codes: ['RC_SAFE_LOCK_ENGAGED'] } as const)
          : classify(input, hasPriorSettledRecipient)
        const enrollment = outcome.status === 'AWAITING_GUARDIAN' ? accounts.currentEnrollment(actor.id) : undefined
        const reviewDuration = enrollment ? requestedDuration : undefined
        const nextStatus =
          outcome.status === 'AWAITING_GUARDIAN' && !enrollment ? 'AWAITING_FALLBACK_REVIEW' : outcome.status
        const reasonCodes = [...outcome.reason_codes]
        if (nextStatus !== 'REJECTED' && payer.thresholdPaise !== null && input.amount_paise >= payer.thresholdPaise) {
          reasonCodes.push('RC_CUSTOMER_ALERT_PREFERENCE')
        }
        if (!reasonCodes.includes('RETRY_OF_PARENT')) {
          reasonCodes.push('RETRY_OF_PARENT')
        }
        const childPayment: PayerPayment = {
          id: `pg_${randomUUID()}`,
          ...outcome,
          status: nextStatus,
          reason_codes: reasonCodes,
          beneficiary_id: input.beneficiary_id,
          beneficiary_display_name: resolveRecipientDisplayName(input.beneficiary_id),
          amount_paise: input.amount_paise,
          purpose: input.purpose,
          direction: 'SENT',
          version: 1,
          parent_payment_id: payment.id,
          guardian_deadline: reviewDuration ? new Date(nowMs + reviewDuration * 1_000).toISOString() : null,
          created_at: nowIso,
          updated_at: nowIso,
          confirmed_at: null,
          debited_amount_paise: 0,
          is_synthetic: true,
          provenance: 'live_mock_session',
        }
        const childRecord: PaymentRecord = {
          payment: childPayment,
          input,
          payer: actor.id,
          guardian: enrollment?.guardianId ?? null,
          enrollmentId: enrollment?.id,
          reviewDuration,
        }
        payments.set(childPayment.id, childRecord)
        creations.set(key, childRecord)
        recordAudit(childRecord, actor.role, 'PAYMENT_SAFE_RETRY_CREATED', 'CREATED')
        return snapshot(childRecord, actor.role)
      }
      if (action === 'cancel' && payment.status !== 'CREATED' && !terminalStatuses.has(payment.status)) {
        const previous = payment.status
        transition(record, 'CANCELLED', new Date(clock()).toISOString())
        recordAudit(record, actor.role, 'PAYMENT_CANCELLED', previous)
        return payment
      }
      throw new MockError(409, 'This action is unavailable for the current payment status.')
    }

    void handle().then(
      (body) => respond(response, clock(), 200, body),
      (error: unknown) => {
        const known = error instanceof MockError
        respond(response, clock(), known ? error.status : 500, {
          detail: known ? error.message : 'The local demo API encountered an error.',
        })
      },
    )
  }
}
