import { useEffect, useState } from 'react'
import { languages, translator, type Locale } from '../locales/messages.ts'
import type { MessageKey } from '../locales/en.ts'
import { formatRupees } from '../services/demoSession.ts'
import { getPaymentRisk } from '../services/paymentApi.ts'
import type { PayerPayment, PaymentRiskExplanation } from '../types/payment.ts'

const cues = new Map<string, MessageKey>([
  ['urgency', 'cueUrgency'], ['secrecy', 'cueSecrecy'],
  ['authority_impersonation', 'cueAuthority'], ['threat', 'cueThreat'],
  ['credential_request', 'cueCredential'], ['remote_control', 'cueRemote'],
])

interface Props {
  token: string
  payment: PayerPayment
  locale: Locale
  loadedRisk?: PaymentRiskExplanation | null
}

export function RiskBreakdown(props: Props) {
  const { token, payment } = props
  return <Evaluation key={JSON.stringify([token, payment.id, payment.version])} {...props} />
}

function Evaluation({ token, payment, locale, loadedRisk }: Props) {
  const t = translator(locale)
  const [result, setResult] = useState<PaymentRiskExplanation | null>()
  useEffect(() => {
    if (loadedRisk !== undefined) return
    const controller = new AbortController()
    void getPaymentRisk(token, payment.id, controller.signal).then(data => {
      if (!controller.signal.aborted) setResult(data)
    })
    return () => controller.abort()
  }, [token, payment.id, loadedRisk])

  const risk = loadedRisk === undefined ? result : loadedRisk
  const matched = risk?.payment_id === payment.id && risk.tier === payment.tier ? risk : null
  const ev = matched?.evaluation
  const held = payment.tier === 3 && ['AWAITING_GUARDIAN', 'AWAITING_FALLBACK_REVIEW'].includes(payment.status)
  const missing = t('riskMissing')
  const hops = ev?.graph_hop_count
  const graph = !ev?.graph_checked ? missing : hops == null ? t('graphNone')
    : hops === 0 ? t('graphDirect') : t('graphDistance') + ' ' + hops
  const rows: [MessageKey, string | number][] = []
  if (matched?.risk_score != null) rows.push(['policyScore', matched.risk_score])
  if (payment.purpose === 'kyc_verification') rows.push(['riskPurpose', t('kyc_verification')])
  if (ev) {
    if (ev.advisory_score != null) rows.push(['advisoryScoreLabel', ev.advisory_score + ' / 100'])
    rows.push(['graphLabel', graph])
    rows.push(['riskMedian', ev.baseline_median_paise == null ? missing :
      formatRupees(ev.baseline_median_paise, languages[locale].region) +
      (ev.deviation_multiple == null ? '' : ' · ' + ev.deviation_multiple.toLocaleString(languages[locale].region) + '×')])
    rows.push(['riskAttempts', ev.attempts_in_window == null || !ev.rolling_window_minutes ? missing :
      ev.attempts_in_window + ' / ' + ev.rolling_window_minutes + ' ' + t('riskMinutes')])
    rows.push(['riskSplit', ev.structuring_suspected == null ? missing : t(ev.structuring_suspected ? 'riskFlag' : 'riskClear')])
    rows.push(['riskCues', !ev.purpose_cues ? missing : ev.purpose_cues.length ?
      ev.purpose_cues.map(cue => t(cues.get(cue) ?? 'riskFlag')).join(', ') : t('riskClear')])
    if (ev.transcript_coercion != null) rows.push(['riskTranscript', t(ev.transcript_coercion ? 'riskFlag' : 'riskClear')])
  }
  return (
    <section className="risk-breakdown" aria-label={t('riskTitle')}>
      <header><h3>{t('riskTitle')}</h3>
        <span className={held ? 'risk-held' : ''}>{t('policyTier')} {payment.tier}{held && ' · ' + t('riskHeld')}</span>
      </header>
      {rows.length > 0 && <dl>{rows.map(([label, value]) =>
        <div key={label}><dt>{t(label)}</dt><dd>{value}</dd></div>)}</dl>}
      {!ev && <p role="status">{t(risk === undefined ? 'riskLoading' : 'riskMissing')}</p>}
    </section>
  )
}
