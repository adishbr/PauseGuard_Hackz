import { isReference } from './demoSession.ts'
import { paymentStatuses } from '../types/payment.ts'
import type { GuardianPayment, PayerPayment, Role, Status } from '../types/payment.ts'

const statuses = new Set<string>(paymentStatuses)
const guardianFields = new Set(['id', 'status', 'tier', 'guardian_deadline', 'message'])

function isObject(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === 'object' && !Array.isArray(value)
}

function optionalIsoString(value: unknown): string | null | undefined {
  if (value === undefined) return undefined
  if (value === null || value === '') return null
  if (typeof value === 'string' && Number.isFinite(Date.parse(value))) return value
  return undefined
}

export function parsePayment(value: unknown, role: 'payer', id?: string): PayerPayment | undefined
export function parsePayment(value: unknown, role: 'guardian', id?: string): GuardianPayment | undefined
export function parsePayment(value: unknown, role: Role, id?: string): PayerPayment | GuardianPayment | undefined
export function parsePayment(value: unknown, role: Role, id?: string) {
  if (!isObject(value)) return
  const { id: reference, status, tier, guardian_deadline: deadline } = value
  if (typeof reference !== 'string' || !isReference(reference) || (id && id !== reference) ||
      typeof status !== 'string' || !statuses.has(status) ||
      (tier !== 0 && tier !== 1 && tier !== 2 && tier !== 3) ||
      !(deadline === null || (typeof deadline === 'string' && Number.isFinite(Date.parse(deadline)))) ||
      (status === 'AWAITING_GUARDIAN' && deadline === null)) return
  const summary = { id: reference, status: status as Status, tier, guardian_deadline: deadline } as const

  if (role === 'guardian') {
    if (typeof value.message !== 'string' || Object.keys(value).some((key) => !guardianFields.has(key))) return
    return { ...summary, message: value.message }
  }

  const { amount_paise, beneficiary_id, purpose, risk_score, reason_codes, version } = value
  if (typeof amount_paise !== 'number' || !Number.isSafeInteger(amount_paise) || amount_paise <= 0 ||
      typeof beneficiary_id !== 'string' || !beneficiary_id || typeof purpose !== 'string' || !purpose ||
      (risk_score !== undefined && (typeof risk_score !== 'number' || !Number.isFinite(risk_score))) ||
      (reason_codes !== undefined && (!Array.isArray(reason_codes) || !reason_codes.every((reason) => typeof reason === 'string'))) ||
      typeof version !== 'number' || !Number.isSafeInteger(version) || version < 1) return

  if (
    value.debited_amount_paise !== undefined &&
    value.debited_amount_paise !== null &&
    (typeof value.debited_amount_paise !== 'number' ||
      !Number.isSafeInteger(value.debited_amount_paise) ||
      value.debited_amount_paise < 0)
  ) {
    return
  }

  const parsed: PayerPayment = {
    ...summary,
    amount_paise,
    beneficiary_id,
    purpose,
    risk_score: typeof risk_score === 'number' ? risk_score : 0,
    reason_codes: Array.isArray(reason_codes) ? reason_codes : [],
    version,
  }

  if (typeof value.beneficiary_display_name === 'string' || value.beneficiary_display_name === null) {
    parsed.beneficiary_display_name = value.beneficiary_display_name
  }
  if (value.direction === 'SENT' || value.direction === null) {
    parsed.direction = value.direction
  }
  if (typeof value.assigned_guardian_id === 'string' || value.assigned_guardian_id === null) {
    parsed.assigned_guardian_id = value.assigned_guardian_id
  }
  if (typeof value.parent_payment_id === 'string' || value.parent_payment_id === null) {
    parsed.parent_payment_id = value.parent_payment_id
  }
  if (typeof value.step_up_verified === 'boolean') {
    parsed.step_up_verified = value.step_up_verified
  }
  const createdAt = optionalIsoString(value.created_at)
  if (createdAt !== undefined) parsed.created_at = createdAt
  const updatedAt = optionalIsoString(value.updated_at)
  if (updatedAt !== undefined) parsed.updated_at = updatedAt
  const confirmedAt = optionalIsoString(value.confirmed_at)
  if (confirmedAt !== undefined) parsed.confirmed_at = confirmedAt
  const decisionAt = optionalIsoString(value.decision_recorded_at)
  if (decisionAt !== undefined) parsed.decision_recorded_at = decisionAt
  const fallbackAt = optionalIsoString(value.fallback_activated_at)
  if (fallbackAt !== undefined) parsed.fallback_activated_at = fallbackAt
  if (typeof value.debited_amount_paise === 'number' || value.debited_amount_paise === null) {
    parsed.debited_amount_paise = value.debited_amount_paise
  }
  if (typeof value.is_synthetic === 'boolean') {
    parsed.is_synthetic = value.is_synthetic
  }
  if (typeof value.provenance === 'string' || value.provenance === null) {
    parsed.provenance = value.provenance
  }

  return parsed
}
