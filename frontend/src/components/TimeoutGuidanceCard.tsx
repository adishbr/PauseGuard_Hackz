import { useEffect, useRef, useState } from 'react'
import type { MessageKey } from '../locales/en.ts'
import { translator } from '../locales/messages.ts'
import type { Locale } from '../locales/messages.ts'
import {
  activateBackupGuardian,
  getBackupGuardianEligibility,
  payerAction,
  paymentError,
  retryPayment,
} from '../services/paymentApi.ts'
import type { PayerPayment, PaymentSnapshot } from '../types/payment.ts'
import { buildTimeoutGuidance, getOrCreateRetryKey } from '../utils/timeoutGuidance.ts'
import { Icon } from './Icon.tsx'

export function TimeoutGuidanceCard({
  token,
  payment,
  extraReasonCodes,
  locale,
  showHeadlineBanner = false,
  disabled = false,
  onRetried,
  onCurrentPaymentUpdated,
  onFeedback,
}: {
  token: string
  payment: PayerPayment
  extraReasonCodes?: readonly string[]
  locale: Locale
  showHeadlineBanner?: boolean
  disabled?: boolean
  onRetried?: (childSnapshot: PaymentSnapshot) => void
  onCurrentPaymentUpdated?: (snapshot: PaymentSnapshot) => void
  onFeedback?: (key: MessageKey) => void
}) {
  const t = translator(locale)
  const [backupEligible, setBackupEligible] = useState(false)
  const [busyAction, setBusyAction] = useState<'retry' | 'backup' | 'cancel' | null>(null)
  const [errorKey, setErrorKey] = useState<MessageKey | null>(null)
  const [statusKey, setStatusKey] = useState<MessageKey | null>(null)
  const inFlightRef = useRef(false)

  const effectiveReasons =
    payment.reason_codes.length > 0
      ? payment.reason_codes
      : extraReasonCodes
        ? [...extraReasonCodes]
        : []

  const guidance = buildTimeoutGuidance(
    {
      status: payment.status,
      guardian_deadline: payment.guardian_deadline,
      fallback_activated_at: payment.fallback_activated_at,
      reason_codes: effectiveReasons,
    },
    locale,
    t,
  )

  useEffect(() => {
    if (payment.status !== 'AWAITING_FALLBACK_REVIEW') {
      setBackupEligible(false)
      return
    }
    const controller = new AbortController()
    void getBackupGuardianEligibility(token, payment.assigned_guardian_id, controller.signal).then(
      (res) => {
        if (!controller.signal.aborted) {
          setBackupEligible(res.eligible)
        }
      },
    )
    return () => controller.abort()
  }, [token, payment.id, payment.status, payment.assigned_guardian_id])

  if (!guidance) return null

  async function handleRetry() {
    if (inFlightRef.current || disabled) return
    inFlightRef.current = true
    setBusyAction('retry')
    setErrorKey(null)
    setStatusKey(null)
    const idempotencyKey = getOrCreateRetryKey(payment.id)
    try {
      const childSnapshot = await retryPayment(token, payment.id, idempotencyKey)
      onRetried?.(childSnapshot)
    } catch (err) {
      setErrorKey(paymentError(err).key)
    } finally {
      inFlightRef.current = false
      setBusyAction(null)
    }
  }

  async function handleBackupFailover() {
    if (inFlightRef.current || disabled || !backupEligible) return
    inFlightRef.current = true
    setBusyAction('backup')
    setErrorKey(null)
    setStatusKey(null)
    try {
      const updated = await activateBackupGuardian(token, payment.id)
      setStatusKey('timeoutBackupRouted')
      onFeedback?.('timeoutBackupRouted')
      onCurrentPaymentUpdated?.(updated)
    } catch (err) {
      setBackupEligible(false)
      setErrorKey(paymentError(err).key)
    } finally {
      inFlightRef.current = false
      setBusyAction(null)
    }
  }

  async function handleCancel() {
    if (inFlightRef.current || disabled) return
    inFlightRef.current = true
    setBusyAction('cancel')
    setErrorKey(null)
    setStatusKey(null)
    try {
      const updated = await payerAction(token, payment.id, 'cancel')
      onFeedback?.('feedbackCancelled')
      onCurrentPaymentUpdated?.(updated)
    } catch (err) {
      setErrorKey(paymentError(err).key)
    } finally {
      inFlightRef.current = false
      setBusyAction(null)
    }
  }

  const controlsDisabled = disabled || busyAction !== null

  return (
    <div
      className="timeout-guidance-card"
      data-adviser-kind={guidance.adviserKind}
      aria-label={t('timeoutGuidanceEyebrow')}
    >
      <div className="timeout-guidance-top">
        <span className="pill caution timeout-guidance-pill">
          <Icon name="lock" size={13} />
          <span>{t('timeoutGuidanceEyebrow')}</span>
        </span>
      </div>

      {showHeadlineBanner && (
        <div className="timeout-guidance-headline-box" role="status">
          <h3>{guidance.headline}</h3>
          <p>{guidance.detail}</p>
        </div>
      )}

      <div className="timeout-guidance-section">
        <div className="timeout-guidance-subhead">
          <Icon name="alertTriangle" size={16} />
          <h4>{t('timeoutWhyHeading')}</h4>
        </div>
        <p className="timeout-guidance-explanation">{guidance.explanation}</p>
      </div>

      <div className="timeout-guidance-section">
        <div className="timeout-guidance-subhead">
          <Icon name="phone" size={16} />
          <h4>{t('timeoutNextStepsHeading')}</h4>
        </div>
        <ul className="timeout-guidance-steps">
          {guidance.nextSteps.map((step, idx) => (
            <li key={idx}>{step}</li>
          ))}
        </ul>
      </div>

      {errorKey && (
        <p className="notice timeout-guidance-feedback" role="alert">
          {t(errorKey)}
        </p>
      )}
      {statusKey && !errorKey && (
        <p className="form-note status-banner timeout-guidance-feedback" role="status">
          {t(statusKey)}
        </p>
      )}

      <div className="actions timeout-guidance-actions">
        <button
          type="button"
          className="primary timeout-retry-btn"
          disabled={controlsDisabled}
          onClick={() => void handleRetry()}
        >
          <Icon name="refresh" size={16} />
          <span>{t('timeoutRetryButton')}</span>
        </button>

        {backupEligible && (
          <button
            type="button"
            className="secondary timeout-backup-btn"
            disabled={controlsDisabled}
            onClick={() => void handleBackupFailover()}
          >
            <Icon name="users" size={16} />
            <span>{t('timeoutBackupButton')}</span>
          </button>
        )}

        <button
          type="button"
          className="secondary stop-payment-btn"
          disabled={controlsDisabled}
          onClick={() => void handleCancel()}
        >
          <Icon name="xCircle" size={16} />
          <span>{t('stop')}</span>
        </button>
      </div>
    </div>
  )
}
