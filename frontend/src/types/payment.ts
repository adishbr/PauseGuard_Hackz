export const paymentStatuses = [
  'CREATED',
  'AWAITING_WARNING',
  'AWAITING_STEP_UP',
  'AWAITING_GUARDIAN',
  'AWAITING_FALLBACK_REVIEW',
  'READY_TO_EXECUTE',
  'EXECUTED',
  'REJECTED',
  'CANCELLED',
  'EXPIRED',
  'FAILED',
] as const

export type Status = (typeof paymentStatuses)[number]
export type Role = 'payer' | 'guardian'
export type Tier = 0 | 1 | 2 | 3

export const terminalStatuses: ReadonlySet<Status> = new Set([
  'EXECUTED',
  'REJECTED',
  'CANCELLED',
  'EXPIRED',
  'FAILED',
])

interface PaymentSummary {
  id: string
  status: Status
  tier: Tier
  guardian_deadline: string | null
}

export interface PayerPayment extends PaymentSummary {
  amount_paise: number
  beneficiary_id: string
  beneficiary_display_name?: string | null
  purpose: string
  direction?: 'SENT' | null
  risk_score: number
  reason_codes: string[]
  version: number
  assigned_guardian_id?: string | null
  parent_payment_id?: string | null
  step_up_verified?: boolean
  created_at?: string | null
  updated_at?: string | null
  confirmed_at?: string | null
  decision_recorded_at?: string | null
  fallback_activated_at?: string | null
  debited_amount_paise?: number | null
  is_synthetic?: boolean
  provenance?: string | null
}

export interface GuardianPayment extends PaymentSummary {
  message: string
}

export interface PaymentEventItem {
  id?: string
  append_seq?: number
  event_type: string
  payment_id: string
  status?: string
  actor_role?: string
  timestamp?: string | null
  created_at?: string | null
  provenance?: string | null
  is_synthetic?: boolean
  payload?: Record<string, unknown> | null
}

export interface PaymentRiskExplanation {
  risk_score?: number
  evaluation?: import('../services/paymentApi.ts').PaymentEvaluation
  payment_id: string
  tier: number
  is_hard_blocked: boolean
  requires_guardian: boolean
  requires_warning_ack: boolean
  reasons: string[]
}

export interface PaymentHistoryQuery {
  limit?: number
  offset?: number
  q?: string
  status?: string
  beneficiary_id?: string
  settled_only?: boolean
  before?: string
  date_from?: string
  date_to?: string
}

export interface PaymentHistoryPage {
  items: PayerPayment[]
  totalCount: number
  hasMore: boolean
  limit: number
  offset: number
}

export interface CreatePayment {
  beneficiary_id: string
  amount_paise: number
  purpose: string
  idempotency_key: string
}

export interface PaymentSnapshot {
  payment: PayerPayment | GuardianPayment
  serverOffset: number
  reviewDuration: 30 | 45 | 60 | undefined
}
