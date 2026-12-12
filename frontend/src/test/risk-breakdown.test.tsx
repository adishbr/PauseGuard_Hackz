import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { TimeoutGuidanceCard } from '../components/TimeoutGuidanceCard.tsx'
import { RiskBreakdown } from '../components/RiskBreakdown.tsx'
import type { PayerPayment } from '../types/payment.ts'
import { en } from '../locales/en.ts'

const payment: PayerPayment = {
  id: 'pg_12345', status: 'AWAITING_FALLBACK_REVIEW', tier: 3, version: 2,
  assigned_guardian_id: 'primary', guardian_deadline: '2026-11-09T10:00:30Z',
  reason_codes: ['RC_NEW_BENEFICIARY'], risk_score: 90,
  purpose: 'purchase', amount_paise: 350000, beneficiary_id: 'recipient',
}
afterEach(() => { cleanup(); vi.unstubAllGlobals() })

function setup(backup?: string) {
  const posts: { path: string; key?: string }[] = []
  vi.stubGlobal('fetch', async (path: string, options: RequestInit) => {
    if (path.endsWith('/guardian/status')) return Response.json({
      has_backup_guardian: Boolean(backup),
      backup_enrollment: backup ? { status: 'active', guardian_id: backup } : null,
    })
    if (path.endsWith('/risk')) return Response.json({
      payment_id: payment.id, tier: 3, risk_score: 90,
      evaluation: { advisory_score: 0, graph_checked: true, purpose_cues: ['urgency'], attempts_in_window: 3,
        rolling_window_minutes: 60, structuring_suspected: false },
    })
    posts.push({ path, key: JSON.parse(String(options.body)).idempotency_key })
    return Response.json({}, { status: 409 })
  })
  render(<TimeoutGuidanceCard token="payer" payment={payment} locale="en" />)
  return posts
}

it('keeps stop available, links to enrollment and uses only retry with a stable key', async () => {
  const posts = setup()
  expect(await screen.findByRole('link')).toHaveAttribute('href', '/payer/enrollment')
  expect(await screen.findByText(en.graphNone)).toBeVisible()
  expect(screen.getByText('0 / 100')).toBeVisible()
  expect(screen.getByText('90')).toBeVisible()
  expect(screen.getByText('3 / 60 min')).toBeVisible()
  expect(screen.getByText(en.cueUrgency)).toBeVisible()
  expect(screen.getByText(en.riskClear)).toBeVisible()
  expect(screen.getByRole('button', { name: en.stop })).toBeEnabled()
  const retry = screen.getByRole('button', { name: en.timeoutRetryButton })
  expect(retry).toBeDisabled()
  fireEvent.click(screen.getByRole('checkbox'))
  expect(posts).toHaveLength(0)
  for (let i = 0; i < 2; i++) {
    fireEvent.click(retry)
    await waitFor(() => expect(retry).toBeEnabled())
  }
  expect(posts.map(p => p.path)).toEqual(Array(2).fill('/api/v2/payments/pg_12345/retry'))
  expect(posts[0]?.key).toBeTruthy()
  expect(posts[0]?.key).toEqual(posts[1]?.key)
})

it('offers backup review independently of self-verification', async () => {
  const posts = setup('other')
  const button = await screen.findByRole('button', { name: en.timeoutBackupButton })
  expect(screen.getByRole('checkbox')).not.toBeChecked()
  fireEvent.click(button)
  await screen.findByRole('alert')
  expect(posts.map(p => p.path)).toEqual(['/api/v2/payments/pg_12345/fallback/backup'])
})

it('does not route back to the timed-out guardian', async () => {
  setup('primary')
  await screen.findByText(en.backupSame, { exact: false })
  expect(screen.queryByText(en.timeoutBackupButton)).toBeNull()
})

it.each([[true, 0, en.graphDirect], [true, 2, en.graphDistance + ' 2'], [false, undefined, en.riskMissing]] as const)(
  'distinguishes graph checked=%s distance=%s', (checked, hops, expected) => {
    render(<RiskBreakdown token="payer" locale="en" payment={payment} loadedRisk={{
      payment_id: payment.id, tier: 3, reasons: [], is_hard_blocked: false,
      requires_guardian: true, requires_warning_ack: false,
      evaluation: { graph_checked: checked, graph_hop_count: hops },
    }} />)
    expect(screen.getByText(en.graphLabel).nextElementSibling).toHaveTextContent(expected)
    expect(screen.queryByText(en.graphNone)).toBeNull()
  })

it('does not require self-verification to stop the payment', async () => {
  const posts = setup()
  await screen.findByRole('link')
  fireEvent.click(screen.getByRole('button', { name: en.stop }))
  await screen.findByRole('alert')
  expect(posts.map(p => p.path)).toEqual(['/api/v2/payments/pg_12345/cancel'])
})
