import { languages } from '../locales/messages.ts'
import type { Locale, Translate } from '../locales/messages.ts'
import { formatRupees } from '../services/demoSession.ts'
import type { PayerPayment } from '../types/payment.ts'
import {
  formatPurposeLabel,
  formatTimeOnly,
  formatTimestamp,
  getRecipientName,
  PAYER_STATUS_META,
} from '../utils/paymentPresentation.ts'
import { recipientInitials } from '../utils/recipients.ts'
import { Icon } from './Icon.tsx'

export function PaymentHistoryRow({
  payment,
  locale,
  t,
  onOpen,
  href,
  showDate = false,
  compact = false,
}: {
  payment: PayerPayment
  locale: Locale
  t: Translate
  onOpen?: (paymentId: string) => void
  href?: string
  showDate?: boolean
  compact?: boolean
}) {
  const recipientName = getRecipientName(payment)
  const initials = recipientInitials(recipientName)
  const meta = PAYER_STATUS_META[payment.status]
  const formattedAmount = formatRupees(payment.amount_paise, languages[locale].region)
  const timeLabel = showDate
    ? formatTimestamp(payment.created_at, locale, { day: 'numeric', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit' })
    : formatTimeOnly(payment.created_at, locale)
  const hasDirection = payment.direction === 'SENT' || payment.direction === undefined

  const inner = (
    <>
      <div className="history-row-avatar" aria-hidden="true">
        <span>{initials}</span>
      </div>

      <div className="history-row-main">
        <div className="history-row-top">
          <strong className="history-recipient-name">{recipientName}</strong>
          <span
            className={`history-amount${payment.status === 'EXECUTED' ? ' is-settled' : ' is-unsettled'}`}
          >
            {formattedAmount}
          </span>
        </div>

        <div className="history-row-bottom">
          <div className="history-row-submeta">
            {hasDirection && (
              <span className="history-direction-tag">
                <Icon name="arrowUpRight" size={12} />
                {t('directionSent')}
              </span>
            )}
            {!compact && (
              <span className="history-purpose-text">{formatPurposeLabel(payment.purpose, t)}</span>
            )}
            <span className="history-time-text">{timeLabel ?? t('timestampUnavailable')}</span>
          </div>

          <span className={`pill ${meta.tone} history-status-pill`}>
            <Icon name={meta.icon} size={13} />
            <span>{t(meta.badgeKey)}</span>
          </span>
        </div>
      </div>

      <span className="history-row-chevron" aria-hidden="true">
        <Icon name="chevronRight" size={16} />
      </span>
    </>
  )

  if (href) {
    return (
      <a
        href={href}
        className={`history-entry-row${compact ? ' is-compact' : ''}`}
        onClick={(event) => {
          if (
            onOpen &&
            event.button === 0 &&
            !event.metaKey &&
            !event.ctrlKey &&
            !event.shiftKey &&
            !event.altKey
          ) {
            event.preventDefault()
            onOpen(payment.id)
          }
        }}
      >
        {inner}
      </a>
    )
  }

  if (onOpen) {
    return (
      <button
        type="button"
        className={`history-entry-row is-button${compact ? ' is-compact' : ''}`}
        onClick={() => onOpen(payment.id)}
      >
        {inner}
      </button>
    )
  }

  return <div className={`history-entry-row is-static${compact ? ' is-compact' : ''}`}>{inner}</div>
}
