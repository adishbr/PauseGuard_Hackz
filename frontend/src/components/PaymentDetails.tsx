import { useCallback, useEffect, useState } from 'react'
import { languages, translator } from '../locales/messages.ts'
import type { Locale } from '../locales/messages.ts'
import { isRealBackendMode } from '../services/backendMode.ts'
import { formatRupees } from '../services/demoSession.ts'
import {
  activateFallback,
  getPayment,
  getPaymentEvents,
  getPaymentRisk,
  paymentError,
} from '../services/paymentApi.ts'
import type { ApiError } from '../services/paymentApi.ts'
import { terminalStatuses } from '../types/payment.ts'
import type { PayerPayment, PaymentEventItem, PaymentRiskExplanation } from '../types/payment.ts'
import {
  describeDebitOutcome,
  describeEventLabel,
  filterDisplayableReasons,
  formatPurposeLabel,
  formatTimestamp,
  getRecipientName,
  PAYER_STATUS_META,
  translateReasonCode,
} from '../utils/paymentPresentation.ts'
import { recipientInitials } from '../utils/recipients.ts'
import { Icon } from './Icon.tsx'
import { PaymentStatus } from './PaymentStatus.tsx'
import { RiskBreakdown } from './RiskBreakdown.tsx'
import { TimeoutGuidanceCard } from './TimeoutGuidanceCard.tsx'

export function PaymentDetails({
  token,
  paymentId,
  locale,
  onBack,
  onSelectPayment,
  onPaymentChanged,
}: {
  token: string
  paymentId: string
  locale: Locale
  onBack: () => void
  onSelectPayment: (nextId: string) => void
  onPaymentChanged?: () => void
}) {
  const t = translator(locale)
  const region = languages[locale].region
  const [payment, setPayment] = useState<PayerPayment | null>(null)
  const [events, setEvents] = useState<PaymentEventItem[]>([])
  const [loadedRisk, setLoadedRisk] = useState<PaymentRiskExplanation | null>()
  const extraReasons = loadedRisk?.reasons ?? []
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<ApiError | null>(null)
  const [copied, setCopied] = useState<'copied' | 'copyFallback' | null>(null)
  const [manageOpen, setManageOpen] = useState(false)
  const [reloadTick, setReloadTick] = useState(0)

  const reload = useCallback(() => {
    setReloadTick((n) => n + 1)
  }, [])

  useEffect(() => {
    const controller = new AbortController()
    setLoading(true)
    setError(null)

    void (async () => {
      try {
        let snapshot = await getPayment('payer', token, paymentId, controller.signal)
        if (controller.signal.aborted) return
        if (
          isRealBackendMode() &&
          snapshot.payment.status === 'AWAITING_GUARDIAN' &&
          snapshot.payment.guardian_deadline &&
          Date.parse(snapshot.payment.guardian_deadline) <= Date.now() + snapshot.serverOffset
        ) {
          try {
            snapshot = await activateFallback(token, paymentId)
          } catch {
            snapshot = await getPayment('payer', token, paymentId, controller.signal)
          }
          if (controller.signal.aborted) return
        }
        const p = snapshot.payment
        setPayment(p)

        const [loadedEvents, riskInfo] = await Promise.all([
          getPaymentEvents(token, paymentId, controller.signal).catch(() => [] as PaymentEventItem[]),
          p.reason_codes.length === 0 && p.tier > 0
            ? getPaymentRisk(token, paymentId, controller.signal)
            : Promise.resolve(undefined),
        ])
        if (controller.signal.aborted) return
        setEvents(loadedEvents)
        setLoadedRisk(riskInfo)
        setLoading(false)
      } catch (err) {
        if (controller.signal.aborted) return
        setError(paymentError(err))
        setLoading(false)
      }
    })()

    return () => controller.abort()
  }, [token, paymentId, reloadTick])

  useEffect(() => {
    if (payment?.status !== 'AWAITING_GUARDIAN' || !payment.guardian_deadline) return
    const msUntilDeadline = Math.max(250, Date.parse(payment.guardian_deadline) - Date.now() + 300)
    const timer = window.setTimeout(() => {
      reload()
    }, msUntilDeadline)
    return () => window.clearTimeout(timer)
  }, [payment?.id, payment?.status, payment?.guardian_deadline, reload])

  async function copyReference(ref: string) {
    try {
      await navigator.clipboard.writeText(ref)
      setCopied('copied')
    } catch {
      setCopied('copyFallback')
    }
  }

  const isTerminal = payment ? terminalStatuses.has(payment.status) : false
  const isFallback = payment?.status === 'AWAITING_FALLBACK_REVIEW'
  const canManageLive = Boolean(
    payment &&
      !isFallback &&
      ((!isTerminal && payment.status !== 'CREATED') ||
        (isRealBackendMode() && payment.status === 'REJECTED')),
  )

  if (loading && !payment) {
    return (
      <section className="card workspace-card history-detail-card" aria-busy="true">
        <div className="history-detail-topbar">
          <button type="button" className="text-button history-back-btn" onClick={onBack}>
            <Icon name="arrowLeft" size={16} />
            <span>{t('backToHistory')}</span>
          </button>
        </div>
        <div className="session-loading-state" role="status">
          <span className="spinner" aria-hidden="true" />
          <span>{t('checkingStatus')}</span>
        </div>
      </section>
    )
  }

  if (error && !payment) {
    return (
      <section className="card workspace-card history-detail-card" aria-labelledby="detail-error-heading">
        <div className="history-detail-topbar">
          <button type="button" className="text-button history-back-btn" onClick={onBack}>
            <Icon name="arrowLeft" size={16} />
            <span>{t('backToHistory')}</span>
          </button>
        </div>
        <div className="notice history-error-box" role="alert">
          <h2 id="detail-error-heading">{t('unavailable')}</h2>
          <p>{t(error.key)}</p>
          <div className="actions">
            <button type="button" className="secondary" onClick={reload}>
              <Icon name="refresh" size={15} />
              <span>{t('retryLoad')}</span>
            </button>
            <button type="button" className="text-button" onClick={onBack}>
              {t('backToHistory')}
            </button>
          </div>
        </div>
      </section>
    )
  }

  if (!payment) return null

  const meta = PAYER_STATUS_META[payment.status]
  const recipientName = getRecipientName(payment)
  const initials = recipientInitials(recipientName)
  const debitOutcome = describeDebitOutcome(payment, locale, t)
  const createdFormatted = formatTimestamp(payment.created_at, locale)
  const outcomeIso =
    payment.confirmed_at ?? payment.decision_recorded_at ?? payment.fallback_activated_at ?? null
  const outcomeFormatted = formatTimestamp(outcomeIso, locale)
  const isSeededSynthetic = payment.provenance === 'synthetic_90d_history_seed'
  const isGuardianTimeout = Boolean(
    isFallback && (payment.guardian_deadline !== null || payment.fallback_activated_at),
  )
  const effectiveReasons = filterDisplayableReasons(
    payment.reason_codes.length > 0 ? payment.reason_codes : extraReasons,
  )
  const tierLabels = ['routineTier', 'warningTier', 'stepUpTier', 'restrictionTier'] as const

  return (
    <div className="payer-stage-stack">
      <section
        className={`card workspace-card history-detail-card tone-${meta.tone}`}
        aria-labelledby="payment-detail-heading"
      >
        <div className="history-detail-topbar">
          <button type="button" className="text-button history-back-btn" onClick={onBack}>
            <Icon name="arrowLeft" size={16} />
            <span>{t('backToHistory')}</span>
          </button>
          <span className="pill neutral header-tag">
            <Icon name="shieldCheck" size={14} /> {t('simulation')}
          </span>
        </div>

        {/* Recipient & Status Hero */}
        <div className="history-detail-hero">
          <div className="history-detail-recipient-row">
            <div className="history-row-avatar is-large" aria-hidden="true">
              <span>{initials}</span>
            </div>
            <div className="grow">
              <div className="status-eyebrow-row">
                <p className="eyebrow">{t('paymentDetailsTitle')}</p>
                <span className={`pill ${meta.tone}`}>
                  <Icon name={meta.icon} size={13} />
                  <span>{t(meta.badgeKey)}</span>
                </span>
                <span className={`pill ${payment.tier === 3 ? "danger" : "neutral"}`}>{t(tierLabels[payment.tier])}</span>
              </div>
              <h2 id="payment-detail-heading">{recipientName}</h2>
              <p className="history-detail-status-copy">
                {isGuardianTimeout ? t('timeoutExpiredHeadline') : t(meta.detailKey)}
              </p>
            </div>
          </div>
        </div>

        {/* Requested Amount vs Authoritative Debit Outcome */}
        <div className="detail-amount-comparison" role="group" aria-label={t('paymentDetailsTitle')}>
          <div className="detail-amount-box">
            <span className="detail-amount-label">{t('requestedAmount')}</span>
            <strong className="detail-amount-value">
              {formatRupees(payment.amount_paise, region)}
            </strong>
            {(payment.direction === 'SENT' || payment.direction === undefined) && (
              <span className="history-direction-tag">
                <Icon name="arrowUpRight" size={12} /> {t('directionSent')}
              </span>
            )}
          </div>

          <div className={`detail-amount-box is-outcome tone-${debitOutcome.tone}`}>
            <span className="detail-amount-label">{t('debitedOutcome')}</span>
            <strong className="detail-outcome-value">{debitOutcome.headline}</strong>
            <span className="detail-outcome-sub">
              {payment.status === 'EXECUTED'
                ? t('executedTitle')
                : isGuardianTimeout
                  ? t('timeoutExpiredHeadline')
                  : t(meta.titleKey)}
            </span>
          </div>
        </div>

        {loading && (
          <p className="inline-progress" role="status">
            <span className="spinner" aria-hidden="true" />
            <span>{t('checkingStatus')}</span>
          </p>
        )}

        {/* Rule-Based Timeout Guidance (Consistent with Live Payment View) */}
        {isFallback && (
          <TimeoutGuidanceCard
            key={JSON.stringify([token, payment.id, payment.version])}
            token={token}
            payment={payment}
            extraReasonCodes={extraReasons}
            loadedRisk={loadedRisk}
            locale={locale}
            showHeadlineBanner={true}
            disabled={loading}
            onCurrentPaymentUpdated={(updated) => {
              if ('amount_paise' in updated.payment) {
                setPayment(updated.payment)
              }
              reload()
              onPaymentChanged?.()
            }}
            onRetried={(childSnapshot) => {
              onPaymentChanged?.()
              onSelectPayment(childSnapshot.payment.id)
            }}
          />
        )}

        {/* Seeded Synthetic Provenance Banner */}
        {isSeededSynthetic && (
          <div className="synthetic-provenance-banner" role="note">
            <Icon name="info" size={16} />
            <span>{t('syntheticSeedNotice')}</span>
          </div>
        )}

        {/* Authoritative Payment Metadata */}
        <dl className="payment-details history-metadata-grid">
          <div>
            <dt>{t('recipient')}</dt>
            <dd>{recipientName}</dd>
          </div>
          <div>
            <dt>{t('recipientIdLabel')}</dt>
            <dd>
              <code>{payment.beneficiary_id}</code>
            </dd>
          </div>
          <div>
            <dt>{t('purpose')}</dt>
            <dd>{formatPurposeLabel(payment.purpose, t)}</dd>
          </div>
          <div>
            <dt>{t('createdTimeLabel')}</dt>
            <dd>{createdFormatted ?? t('timestampUnavailable')}</dd>
          </div>
          <div>
            <dt>{t('outcomeTimeLabel')}</dt>
            <dd>{outcomeFormatted ?? t('timestampUnavailable')}</dd>
          </div>
          {payment.parent_payment_id && (
            <div>
              <dt>Parent reference</dt>
              <dd>
                <button
                  type="button"
                  className="text-button"
                  onClick={() => onSelectPayment(payment.parent_payment_id!)}
                >
                  <code>{payment.parent_payment_id}</code>
                </button>
              </dd>
            </div>
          )}
        </dl>

        {/* Reference Copy Bar */}
        <div className="reference">
          <div className="reference-row">
            <div>
              <span className="reference-label">{t('reference')}</span>
              <code>{payment.id}</code>
            </div>
            <button
              className="text-button copy-ref-btn"
              type="button"
              onClick={() => void copyReference(payment.id)}
            >
              <Icon name="copy" size={14} />
              <span>{t('copy')}</span>
            </button>
          </div>
          <div role="status" className="copy-feedback-msg">
            {copied ? t(copied) : ''}
          </div>
        </div>

        {!isFallback && <RiskBreakdown loadedRisk={loadedRisk} token={token} payment={payment} locale={locale} />}
        {/* Owning Payer Risk Explanations (for non-fallback states; fallback uses TimeoutGuidanceCard) */}
        {!isFallback && effectiveReasons.length > 0 && (
          <div className="risk-context">
            <div className="risk-context-head">
              <Icon name="alertTriangle" size={16} />
              <h3>{t('why')}</h3>
            </div>
            <ul className="reasons">
              {effectiveReasons.map((code) => (
                <li key={code}>{translateReasonCode(code, t)}</li>
              ))}
            </ul>
          </div>
        )}

        {/* Recorded Event Timeline */}
        <div className="detail-timeline-section">
          <div className="detail-timeline-head">
            <Icon name="clock" size={16} />
            <h3>{t('timelineTitle')}</h3>
          </div>
          {events.length === 0 ? (
            <p className="field-help">{t('timelineEmpty')}</p>
          ) : (
            <ol className="detail-timeline-list">
              {events.map((ev, index) => {
                const evTs = formatTimestamp(ev.timestamp ?? ev.created_at, locale)
                return (
                  <li
                    key={`${ev.event_type}-${ev.append_seq ?? index}`}
                    className="detail-timeline-item"
                  >
                    <span className="timeline-dot" aria-hidden="true" />
                    <div className="timeline-body">
                      <strong>{describeEventLabel(ev, t)}</strong>
                      <div className="timeline-meta">
                        <span>{evTs ?? t('timestampUnavailable')}</span>
                        {ev.status && <code>{ev.status}</code>}
                      </div>
                    </div>
                  </li>
                )
              })}
            </ol>
          )}
        </div>

        {/* Permitted Server-Authorized Actions (Reusing PaymentStatus) */}
        {canManageLive && (
          <div className="actions detail-manage-dock">
            <button
              type="button"
              className={manageOpen ? 'secondary' : 'primary'}
              onClick={() => setManageOpen((open) => !open)}
            >
              <span>{manageOpen ? 'Hide live action controls' : t('openPaymentReview')}</span>
              <Icon name="arrow" size={16} />
            </button>
          </div>
        )}
      </section>

      {canManageLive && manageOpen && (
        <PaymentStatus
          key={`manage-${payment.id}`}
          role="payer"
          token={token}
          id={payment.id}
          locale={locale}
          onClose={() => {
            setManageOpen(false)
            reload()
            onPaymentChanged?.()
          }}
          onSelectPayment={(nextId) => {
            setManageOpen(false)
            onPaymentChanged?.()
            onSelectPayment(nextId)
          }}
          onPaymentUpdated={(updated) => {
            setPayment(updated)
            reload()
            onPaymentChanged?.()
          }}
        />
      )}
    </div>
  )
}
