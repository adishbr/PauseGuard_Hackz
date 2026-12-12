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
import type { PayerPayment, PaymentSnapshot, PaymentRiskExplanation } from '../types/payment.ts'
import { buildTimeoutGuidance, getOrCreateRetryKey } from '../utils/timeoutGuidance.ts'
import { RiskBreakdown } from './RiskBreakdown.tsx'
import { Icon } from './Icon.tsx'

export function TimeoutGuidanceCard({
  token,
  payment,
  extraReasonCodes,
  loadedRisk,
  locale,
  showHeadlineBanner = false,
  disabled = false,
  onRetried,
  onCurrentPaymentUpdated,
  onFeedback,
}: {
  token: string
  payment: PayerPayment
  loadedRisk?: PaymentRiskExplanation | null
  extraReasonCodes?: readonly string[]
  locale: Locale
  showHeadlineBanner?: boolean
  disabled?: boolean
  onRetried?: (childSnapshot: PaymentSnapshot) => void
  onCurrentPaymentUpdated?: (snapshot: PaymentSnapshot) => void
  onFeedback?: (key: MessageKey) => void
}) {
  const t = translator(locale)
  const [verified, setVerified] = useState(false)
  const [backup, setBackup] = useState<'checking' | 'eligible' | 'missing' | 'same' | 'unavailable'>('checking')
  const backupEligible = backup === 'eligible'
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
      return
    }
    const controller = new AbortController()
    void getBackupGuardianEligibility(token, payment.assigned_guardian_id, controller.signal).then(
      (res) => {
        if (!controller.signal.aborted) {
          if (res.unavailable) setBackup('unavailable')
          else if (res.eligible) setBackup('eligible')
          else setBackup(res.backupGuardianId ? 'same' : 'missing')
        }
      },
    )
    return () => controller.abort()
  }, [token, payment.id, payment.status, payment.assigned_guardian_id])

  if (!guidance) return null

  async function handleRetry() {
    if (!verified || inFlightRef.current || disabled) return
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
      setBackup('unavailable')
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
      className={`timeout-guidance-card${payment.tier === 3 ? " tier-three" : ""}`}
      data-adviser-kind={guidance.adviserKind}
      aria-label={t('timeoutGuidanceEyebrow')}
    >
      <div className="timeout-guidance-top">
        <span className={`pill ${payment.tier === 3 ? "danger" : "caution"} timeout-guidance-pill`}>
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

      <RiskBreakdown loadedRisk={loadedRisk} token={token} payment={payment} locale={locale} />

      {!backupEligible && (
        <p className="backup-info" role="status">
          {t(backup === 'checking' ? 'backupChecking' : backup === 'same' ? 'backupSame'
            : backup === 'missing' ? 'backupMissing' : 'backupUnavailable')}{' '}
          {backup !== 'checking' && <a href="/payer/enrollment">{t('manageGuardians')}</a>}
        </p>
      )}
      <label className="payer-check-in">
        <input type="checkbox" checked={verified} disabled={controlsDisabled}
          onChange={(event) => setVerified(event.currentTarget.checked)} />
        <span>{t('payerVerified')}</span>
      </label>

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
          disabled={controlsDisabled || !verified}
          onClick={() => void handleRetry()}
        >
          <Icon name="refresh" size={16} />
          <span>{t('timeoutRetryButton')}</span>
        </button>

        {backupEligible && (
          <button
            type="button"
            className="primary timeout-backup-btn"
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
