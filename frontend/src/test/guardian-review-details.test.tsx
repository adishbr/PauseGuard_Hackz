import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { GuardianReviewDetails } from '../components/GuardianReviewDetails.tsx'
import { en } from '../locales/en.ts'

afterEach(() => { cleanup(); vi.unstubAllGlobals() })
it('shows the assigned review amount, purpose and genuine risk details', async () => {
  vi.stubGlobal('fetch', async () => Response.json({
    payment_id: 'pg_review', amount_paise: 5500000, purpose: 'kyc_verification',
    risk_score: 75, reason_codes: ['RC_NEW_BENEFICIARY'],
    evaluation: { graph_checked: true, advisory_score: 22, baseline_median_paise: 145000,
      deviation_multiple: 37.93, attempts_in_window: 1, rolling_window_minutes: 60,
      structuring_suspected: false, purpose_cues: [] },
  }))
  render(<GuardianReviewDetails token="assigned" id="pg_review" locale="en" />)
  expect(await screen.findByText('₹55,000.00')).toBeVisible()
  expect(screen.getByText(en.kyc_verification)).toBeVisible()
  expect(screen.getByText(en.graphNone)).toBeVisible()
  expect(screen.getByText('22 / 100')).toBeVisible()
  expect(screen.getByText('1 / 60 min')).toBeVisible()
})
it('withholds details when authorization fails', async () => {
  vi.stubGlobal('fetch', async () => Response.json({}, { status: 403 }))
  render(<GuardianReviewDetails token="unassigned" id="pg_review" locale="en" />)
  expect(await screen.findByText(en.riskMissing)).toBeVisible()
  expect(screen.queryByText('₹55,000.00')).toBeNull()
})
