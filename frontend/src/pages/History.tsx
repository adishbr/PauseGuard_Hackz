import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Icon } from '../components/Icon.tsx'
import { PaymentDetails } from '../components/PaymentDetails.tsx'
import { PaymentHistoryRow } from '../components/PaymentHistoryRow.tsx'
import { translator } from '../locales/messages.ts'
import type { Locale } from '../locales/messages.ts'
import { listPayments, paymentError } from '../services/paymentApi.ts'
import type { ApiError } from '../services/paymentApi.ts'
import type { PayerPayment } from '../types/payment.ts'
import { groupPaymentsByDate } from '../utils/paymentPresentation.ts'

const PAGE_SIZE = 20

type DatePreset = 'all' | '7d' | '30d' | '90d' | 'custom'

function computePresetDateFrom(preset: DatePreset): string | undefined {
  if (preset === 'all' || preset === 'custom') return undefined
  const days = preset === '7d' ? 7 : preset === '30d' ? 30 : 90
  const cutoff = new Date(Date.now() - days * 24 * 60 * 60 * 1_000)
  return cutoff.toISOString().slice(0, 10)
}

export function History({
  token,
  locale,
  selectedPaymentId,
  onOpenPayment,
  onClosePayment,
}: {
  token: string
  locale: Locale
  selectedPaymentId?: string
  onOpenPayment: (paymentId: string) => void
  onClosePayment: () => void
}) {
  const t = translator(locale)
  const [searchInput, setSearchInput] = useState('')
  const [appliedSearch, setAppliedSearch] = useState('')
  const [statusFilter, setStatusFilter] = useState('')
  const [datePreset, setDatePreset] = useState<DatePreset>('all')
  const [customFrom, setCustomFrom] = useState('')
  const [customTo, setCustomTo] = useState('')

  const [items, setItems] = useState<PayerPayment[]>([])
  const [totalCount, setTotalCount] = useState(0)
  const [hasMore, setHasMore] = useState(false)
  const [loading, setLoading] = useState(true)
  const [loadingMore, setLoadingMore] = useState(false)
  const [error, setError] = useState<ApiError | null>(null)
  const [refreshTick, setRefreshTick] = useState(0)
  const loadMoreInFlight = useRef(false)

  useEffect(() => {
    const timer = setTimeout(() => {
      setAppliedSearch(searchInput.trim())
    }, 220)
    return () => clearTimeout(timer)
  }, [searchInput])

  const effectiveDateFrom = useMemo(() => {
    if (datePreset === 'custom') return customFrom || undefined
    return computePresetDateFrom(datePreset)
  }, [datePreset, customFrom])

  const effectiveDateTo = useMemo(() => {
    if (datePreset === 'custom') return customTo || undefined
    return undefined
  }, [datePreset, customTo])

  const hasActiveFilters = Boolean(
    appliedSearch || statusFilter || datePreset !== 'all' || customFrom || customTo,
  )

  const refreshList = useCallback(() => {
    setRefreshTick((n) => n + 1)
  }, [])

  useEffect(() => {
    const controller = new AbortController()
    setLoading(true)
    setError(null)

    void listPayments(
      token,
      {
        limit: PAGE_SIZE,
        offset: 0,
        q: appliedSearch || undefined,
        status: statusFilter || undefined,
        date_from: effectiveDateFrom,
        date_to: effectiveDateTo,
      },
      controller.signal,
    )
      .then((page) => {
        if (controller.signal.aborted) return
        setItems(page.items)
        setTotalCount(page.totalCount)
        setHasMore(page.hasMore)
        setLoading(false)
      })
      .catch((err) => {
        if (controller.signal.aborted) return
        setError(paymentError(err))
        setLoading(false)
      })

    return () => controller.abort()
  }, [token, appliedSearch, statusFilter, effectiveDateFrom, effectiveDateTo, refreshTick])

  async function loadMore() {
    if (loadMoreInFlight.current || loadingMore || !hasMore) return
    loadMoreInFlight.current = true
    setLoadingMore(true)
    setError(null)
    try {
      const nextPage = await listPayments(token, {
        limit: PAGE_SIZE,
        offset: items.length,
        q: appliedSearch || undefined,
        status: statusFilter || undefined,
        date_from: effectiveDateFrom,
        date_to: effectiveDateTo,
      })
      setItems((prev) => {
        const seen = new Set(prev.map((p) => p.id))
        const appended = nextPage.items.filter((p) => !seen.has(p.id))
        return [...prev, ...appended]
      })
      setTotalCount(nextPage.totalCount)
      setHasMore(nextPage.hasMore)
    } catch (err) {
      setError(paymentError(err))
    } finally {
      loadMoreInFlight.current = false
      setLoadingMore(false)
    }
  }

  function clearFilters() {
    setSearchInput('')
    setAppliedSearch('')
    setStatusFilter('')
    setDatePreset('all')
    setCustomFrom('')
    setCustomTo('')
  }

  const grouped = useMemo(() => groupPaymentsByDate(items, locale, t), [items, locale, t])

  if (selectedPaymentId) {
    return (
      <PaymentDetails
        key={selectedPaymentId}
        token={token}
        paymentId={selectedPaymentId}
        locale={locale}
        onBack={onClosePayment}
        onSelectPayment={onOpenPayment}
        onPaymentChanged={refreshList}
      />
    )
  }

  return (
    <div className="payer-stage-stack">
      <section className="card workspace-card history-page-card" aria-labelledby="history-heading">
        <div className="composer-top history-header-row">
          <div>
            <p className="eyebrow">{t('payerWorkspace')}</p>
            <h1 id="history-heading">{t('historyTitle')}</h1>
            <p className="card-lead">{t('historySubtitle')}</p>
          </div>
          <div className="history-header-actions">
            <span className="pill neutral header-tag">
              <Icon name="shieldCheck" size={14} /> {t('simulation')}
            </span>
            <button
              type="button"
              className="secondary history-refresh-btn"
              disabled={loading || loadingMore}
              onClick={refreshList}
            >
              <Icon name="refresh" size={15} />
              <span>{t('retryLoad')}</span>
            </button>
          </div>
        </div>

        {/* Server-Side Search & Filter Controls */}
        <form
          className="history-filter-bar"
          role="search"
          onSubmit={(event) => {
            event.preventDefault()
            setAppliedSearch(searchInput.trim())
          }}
        >
          <div className="history-search-field">
            <label htmlFor="history-search-input">{t('searchHistoryLabel')}</label>
            <div className="history-search-input-wrap">
              <span className="history-search-icon" aria-hidden="true">
                <Icon name="search" size={16} />
              </span>
              <input
                id="history-search-input"
                type="search"
                value={searchInput}
                onChange={(event) => setSearchInput(event.target.value)}
                placeholder={t('searchHistoryPlaceholder')}
                autoComplete="off"
              />
            </div>
          </div>

          <div className="history-filter-select">
            <label htmlFor="history-status-filter">{t('filterStatusLabel')}</label>
            <select
              id="history-status-filter"
              value={statusFilter}
              onChange={(event) => setStatusFilter(event.target.value)}
            >
              <option value="">{t('statusAll')}</option>
              <option value="EXECUTED">{t('statusGroupExecuted')}</option>
              <option value="PENDING">{t('statusGroupPending')}</option>
              <option value="STOPPED">{t('statusGroupStopped')}</option>
              <option value="READY_TO_EXECUTE">{t('statusBadgeReady')}</option>
              <option value="AWAITING_WARNING">{t('statusBadgeWarning')}</option>
              <option value="AWAITING_GUARDIAN">{t('statusBadgeGuardian')}</option>
              <option value="AWAITING_FALLBACK_REVIEW">{t('statusBadgeFallback')}</option>
              <option value="REJECTED">{t('statusBadgeRejected')}</option>
              <option value="CANCELLED">{t('statusBadgeCancelled')}</option>
              <option value="FAILED">{t('statusBadgeFailed')}</option>
              <option value="EXPIRED">{t('statusBadgeExpired')}</option>
            </select>
          </div>

          <div className="history-filter-select">
            <label htmlFor="history-date-filter">{t('filterDateLabel')}</label>
            <select
              id="history-date-filter"
              value={datePreset}
              onChange={(event) => setDatePreset(event.target.value as DatePreset)}
            >
              <option value="all">{t('dateAll')}</option>
              <option value="7d">{t('date7d')}</option>
              <option value="30d">{t('date30d')}</option>
              <option value="90d">{t('date90d')}</option>
              <option value="custom">{t('dateCustom')}</option>
            </select>
          </div>

          {datePreset === 'custom' && (
            <div className="history-custom-dates">
              <div>
                <label htmlFor="history-date-from">{t('dateFromLabel')}</label>
                <input
                  id="history-date-from"
                  type="date"
                  value={customFrom}
                  onChange={(event) => setCustomFrom(event.target.value)}
                />
              </div>
              <div>
                <label htmlFor="history-date-to">{t('dateToLabel')}</label>
                <input
                  id="history-date-to"
                  type="date"
                  value={customTo}
                  onChange={(event) => setCustomTo(event.target.value)}
                />
              </div>
            </div>
          )}
        </form>

        {/* Result Count & Clear Filter Strip */}
        {!loading && (!error || items.length > 0) && (items.length > 0 || hasActiveFilters) && (
          <div className="history-summary-strip" role="status">
            <span>
              {t('showingCount')} <strong>{items.length}</strong> {t('ofTotalCount')}{' '}
              <strong>{totalCount}</strong>
            </span>
            {hasActiveFilters && (
              <button type="button" className="text-button" onClick={clearFilters}>
                {t('clearFilters')}
              </button>
            )}
          </div>
        )}

        {/* Error State */}
        {error && (
          <div className="notice history-error-box" role="alert">
            <p>{t(error.key === 'invalidRequest' ? 'invalidRequest' : 'historyError')}</p>
            <button type="button" className="secondary" onClick={refreshList}>
              <Icon name="refresh" size={15} />
              <span>{t('retryLoad')}</span>
            </button>
          </div>
        )}

        {/* Loading State */}
        {loading ? (
          <div className="session-loading-state history-loading-box" role="status">
            <span className="spinner" aria-hidden="true" />
            <span>{t('loadingHistory')}</span>
          </div>
        ) : items.length === 0 && !error ? (
          /* Empty State (Cold-Start vs Filtered Empty) */
          <div className="history-empty-state" role="status">
            <span className="symbol subtle">
              <Icon name={hasActiveFilters ? 'search' : 'history'} size={20} />
            </span>
            <h2>{t(hasActiveFilters ? 'noFilterMatches' : 'noHistoryYet')}</h2>
            <p className="field-help">
              {t(hasActiveFilters ? 'noFilterMatchesDetail' : 'noHistoryDetail')}
            </p>
            <div className="actions">
              {hasActiveFilters ? (
                <button type="button" className="secondary" onClick={clearFilters}>
                  {t('clearFilters')}
                </button>
              ) : (
                <a className="primary" href="/payer">
                  <span>{t('preparePayment')}</span>
                  <Icon name="arrow" size={16} />
                </a>
              )}
            </div>
          </div>
        ) : (
          /* Date-Grouped Payment List */
          <div className="history-groups-stack">
            {grouped.map((group) => (
              <section
                key={group.dateKey}
                className="history-date-group"
                aria-label={group.heading}
              >
                <h2 className="history-date-heading">{group.heading}</h2>
                <div className="history-group-list">
                  {group.items.map((payment) => (
                    <PaymentHistoryRow
                      key={payment.id}
                      payment={payment}
                      locale={locale}
                      t={t}
                      href={`/payer/history/${encodeURIComponent(payment.id)}`}
                      onOpen={onOpenPayment}
                    />
                  ))}
                </div>
              </section>
            ))}

            {hasMore && (
              <div className="history-load-more-row">
                <button
                  type="button"
                  className="secondary history-load-more-btn"
                  disabled={loadingMore}
                  onClick={() => void loadMore()}
                >
                  {loadingMore && <span className="spinner" aria-hidden="true" />}
                  <span>{t('loadMoreHistory')}</span>
                </button>
              </div>
            )}
          </div>
        )}
      </section>
    </div>
  )
}
