import { useEffect, useState } from 'react'
import { z } from 'zod'
import { languages, translator, type Locale } from '../locales/messages.ts'
import { formatRupees } from '../services/demoSession.ts'
import { formatPurposeLabel, translateReasonCode, filterDisplayableReasons } from '../utils/paymentPresentation.ts'

const schema = z.object({
  payment_id: z.string(), amount_paise: z.number().int().nonnegative(),
  purpose: z.string(), risk_score: z.number(), reason_codes: z.array(z.string()),
  evaluation: z.object({
    graph_checked: z.boolean(),
    graph_hop_count: z.number().int().nonnegative().optional(),
    baseline_median_paise: z.number().int().nonnegative().optional(),
    deviation_multiple: z.number().optional(),
    attempts_in_window: z.number().int().optional(),
    rolling_window_minutes: z.number().int().optional(),
    structuring_suspected: z.boolean().optional(),
    purpose_cues: z.array(z.string()).optional(),
    advisory_score: z.number().optional(),
  }).nullable().optional(),
})

export function GuardianReviewDetails({ token, id, locale }: { token: string; id: string; locale: Locale }) {
  const t = translator(locale)
  const [loaded, setLoaded] = useState<{ id: string; token: string; data: z.infer<typeof schema> | null }>()
  useEffect(() => {
    const controller = new AbortController()
    void fetch('/api/v2/payments/' + encodeURIComponent(id) + '/guardian-review', {
      headers: { Authorization: 'Bearer ' + token }, cache: 'no-store', signal: controller.signal,
    }).then(async response => {
      const parsed = response.ok ? schema.safeParse(await response.json()) : null
      if (!controller.signal.aborted) setLoaded({ id, token,
        data: parsed?.success && parsed.data.payment_id === id ? parsed.data : null })
    }).catch(() => {
      if (!controller.signal.aborted) setLoaded({ id, token, data: null })
    })
    return () => controller.abort()
  }, [token, id])
  const data = loaded?.id === id && loaded.token === token ? loaded.data : undefined
  const ev = data?.evaluation
  const region = languages[locale].region
  return <section className="risk-breakdown" aria-label={t('riskTitle')}>
    <h3>{t('riskTitle')}</h3>
    {!data ? <p role="status">{t(data === undefined ? 'riskLoading' : 'riskMissing')}</p> : <>
      <dl>
        <div><dt>{t('amount')}</dt><dd>{formatRupees(data.amount_paise, region)}</dd></div>
        <div><dt>{t('riskPurpose')}</dt><dd>{formatPurposeLabel(data.purpose, t)}</dd></div>
        <div><dt>{t('policyScore')}</dt><dd>{data.risk_score}</dd></div>
        {ev?.advisory_score != null && <div><dt>{t('advisoryScoreLabel')}</dt><dd>{ev.advisory_score} / 100</dd></div>}
        {ev && <div><dt>{t('graphLabel')}</dt><dd>{!ev.graph_checked ? t('riskMissing') : ev.graph_hop_count == null ? t('graphNone') :
          ev.graph_hop_count === 0 ? t('graphDirect') : t('graphDistance') + ' ' + ev.graph_hop_count}</dd></div>}
        {ev?.baseline_median_paise != null && <div><dt>{t('riskMedian')}</dt><dd>{formatRupees(ev.baseline_median_paise, region)}{ev.deviation_multiple != null && ' · ' + ev.deviation_multiple + '×'}</dd></div>}
        {ev?.attempts_in_window != null && ev.rolling_window_minutes != null && <div><dt>{t('riskAttempts')}</dt><dd>{ev.attempts_in_window} / {ev.rolling_window_minutes} {t('riskMinutes')}</dd></div>}
        {ev?.structuring_suspected != null && <div><dt>{t('riskSplit')}</dt><dd>{t(ev.structuring_suspected ? 'riskFlag' : 'riskClear')}</dd></div>}
        {ev?.purpose_cues && <div><dt>{t('riskCues')}</dt><dd>{ev.purpose_cues.length ? ev.purpose_cues.map(cue => translateReasonCode('RC_COERCION_' + cue.toUpperCase(), t)).join(', ') : t('riskClear')}</dd></div>}
      </dl>
      {!ev && <p>{t('riskMissing')}</p>}
      <ul>{filterDisplayableReasons(data.reason_codes).filter(code => code !== 'RETRY_OF_PARENT').map(code =>
        <li key={code}>{translateReasonCode(code, t)}</li>)}</ul>
    </>}
  </section>
}
