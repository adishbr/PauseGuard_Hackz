import { useEffect, useRef, useState } from "react";
import type { FormEvent } from "react";
import { defaultReviewDuration, parseReviewDuration } from "../../mocks/reviewPreference.ts";
import type { ReviewDuration } from "../../mocks/reviewPreference.ts";
import { beneficiaries, purposes, scenarios } from "../../mocks/scenarios.ts";
import { Icon } from "../components/Icon.tsx";
import { PaymentHistoryRow } from "../components/PaymentHistoryRow.tsx";
import { PaymentStatus } from "../components/PaymentStatus.tsx";
import { PaymentSteps } from "../components/PaymentSteps.tsx";
import type { MessageKey } from "../locales/en.ts";
import { languages, translator } from "../locales/messages.ts";
import type { Locale } from "../locales/messages.ts";
import {
  createPayment,
  getAccountBalance,
  listPayments,
  paymentError,
} from "../services/paymentApi.ts";
import type { ApiError } from "../services/paymentApi.ts";
import {
  decimalRupees,
  formatRupees,
  isReference,
  payerKey,
  reviewKey,
  saveDraft,
  savedDraft,
  storageRead,
  storageWrite,
  toPaise,
} from "../services/demoSession.ts";
import type { CreatePayment, PayerPayment } from "../types/payment.ts";
import { DEMO_RECIPIENT_DIRECTORY } from "../utils/recipients.ts";

const CATALOG_RECIPIENT_IDS = [
  "ben_demo_freshmart_groceries",
  "ben_demo_elm_landlord",
  "ben_demo_bescom_utility",
  "ben_demo_cedar_cafe",
  "ben_demo_namma_metro",
  "ben_demo_kaveri_looms_supplier",
  "ben_demo_deccan_freight",
  "ben_demo_nilgiris_mart",
  "ben_demo_laptop_repair_hub",
  "ben_demo_verification_desk_99",
] as const;

const defaultScenario = scenarios[2];
type DemoPaymentDraft = CreatePayment & { reviewDuration: ReviewDuration };

function restoredDraft(accountId: string): DemoPaymentDraft | undefined {
  const draft = savedDraft(accountId);
  if (!draft) return undefined;
  try {
    const parsed = JSON.parse(draft) as Partial<DemoPaymentDraft>;
    if (
      parsed &&
      typeof parsed.idempotency_key === "string" &&
      parsed.idempotency_key.trim() &&
      typeof parsed.amount_paise === "number" &&
      Number.isSafeInteger(parsed.amount_paise) &&
      parsed.amount_paise > 0 &&
      typeof parsed.beneficiary_id === "string" &&
      (Object.hasOwn(beneficiaries, parsed.beneficiary_id) ||
        Object.hasOwn(DEMO_RECIPIENT_DIRECTORY, parsed.beneficiary_id)) &&
      typeof parsed.purpose === "string" &&
      Object.hasOwn(purposes, parsed.purpose)
    ) {
      return {
        idempotency_key: parsed.idempotency_key,
        amount_paise: parsed.amount_paise,
        beneficiary_id: parsed.beneficiary_id,
        purpose: parsed.purpose,
        reviewDuration: parseReviewDuration(parsed.reviewDuration) ?? defaultReviewDuration,
      };
    }
  } catch {
    // Ignore invalid local demo drafts.
  }
}

function PaymentForm({
  locale,
  onCreated,
  focusHeading,
  reviewDuration,
  accountId,
  token,
  balanceRefreshKey,
}: {
  locale: Locale;
  onCreated: (id: string) => void;
  focusHeading: boolean;
  reviewDuration: ReviewDuration;
  accountId: string;
  token: string;
  balanceRefreshKey: number;
}) {
  const t = translator(locale);
  const region = languages[locale].region;
  const [pending, setPending] = useState(() => restoredDraft(accountId));
  const [beneficiary, setBeneficiary] = useState<string>(
    pending?.beneficiary_id ?? defaultScenario.beneficiary,
  );
  const [amount, setAmount] = useState(
    pending ? decimalRupees(pending.amount_paise) : defaultScenario.amount,
  );
  const [purpose, setPurpose] = useState<string>(pending?.purpose ?? defaultScenario.purpose);
  const [error, setError] = useState<MessageKey>();
  const [invalidAmount, setInvalidAmount] = useState(false);
  const [busy, setBusy] = useState(false);
  const [balancePaise, setBalancePaise] = useState<number | null>(null);
  const sending = useRef(false);
  const amountInput = useRef<HTMLInputElement>(null);
  const heading = useRef<HTMLHeadingElement>(null);

  useEffect(() => {
    if (focusHeading) heading.current?.focus();
  }, [focusHeading]);

  useEffect(() => {
    const controller = new AbortController();
    void getAccountBalance(token, controller.signal).then((res) => {
      if (!controller.signal.aborted && res) {
        setBalancePaise(res.balance_paise);
      }
    });
    return () => controller.abort();
  }, [token, balanceRefreshKey]);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (sending.current) return;
    const paise = toPaise(amount);
    if (paise === null) {
      setInvalidAmount(true);
      amountInput.current?.focus();
      return;
    }
    if (!navigator.onLine) {
      setError("offline");
      return;
    }
    const draft = pending ?? {
      amount_paise: paise,
      beneficiary_id: beneficiary,
      purpose,
      idempotency_key: crypto.randomUUID(),
      reviewDuration,
    };
    sending.current = true;
    setBusy(true);
    setError(undefined);
    setPending(draft);
    saveDraft(accountId, JSON.stringify(draft));
    const { reviewDuration: requestedDuration, ...input } = draft;
    try {
      const { payment } = await createPayment(token, input, requestedDuration);
      if (payment.guardian_deadline && payment.status === "AWAITING_GUARDIAN") {
        storageWrite("localStorage", reviewKey, payment.id);
      }
      onCreated(payment.id);
      saveDraft(accountId, "");
    } catch (failure) {
      const problem = paymentError(failure);
      if ([400, 413, 422, 423].includes(problem.status)) {
        setPending(undefined);
        saveDraft(accountId, "");
      }
      setError(problem.key);
    } finally {
      sending.current = false;
      setBusy(false);
    }
  }

  const isFlagged = beneficiary === "recipient_flagged";
  const isCoercion = purpose === "kyc_verification";
  const isSupplierNew = beneficiary === "supplier_new";

  const forecastTier = isFlagged ? 3 : isCoercion ? 3 : isSupplierNew ? 1 : 0;
  const forecastTone = isFlagged ? "danger" : forecastTier > 0 ? "caution" : "neutral";
  const forecastLabel = isFlagged
    ? "Flagged recipient"
    : isCoercion
      ? "Possible coercion risk"
      : isSupplierNew
        ? "Unfamiliar recipient"
        : "Routine payment details";

  const quickAmounts = ["100.00", "5000.00", "50000.00", "55000.00"];
  const currentAmountPaise = toPaise(amount);
  const exceedsBalance =
    balancePaise !== null && currentAmountPaise !== null && currentAmountPaise > balancePaise;

  return (
    <div className="payer-stage-stack">
      <PaymentSteps current={0} t={t} />

      <section
        className="card workspace-card payment-engine-card"
        aria-labelledby="payment-heading"
      >
        <div className="composer-top">
          <div>
            <p className="eyebrow">{t("payerWorkspace")}</p>
            <h2 id="payment-heading" ref={heading} tabIndex={-1}>
              {t("preparePayment")}
            </h2>
            <p className="card-lead">{t("formHint")}</p>
          </div>
          <span className="pill neutral header-tag">
            <Icon name="shieldCheck" size={14} /> Simulation · No funds move
          </span>
        </div>

        <form noValidate onSubmit={(event) => void submit(event)} className="payment-composer-form">
          <fieldset disabled={Boolean(pending)} className="form-fields composer-grid">
            {/* Hero Rupee Amount Composer */}
            <div className="full form-field amount-composer-panel">
              <div className="amount-label-row">
                <label htmlFor="amount">{t("amountInput")}</label>
                {balancePaise !== null && (
                  <span className="pill neutral mock-balance-pill" role="status">
                    {t("availableMockBalance")}:{" "}
                    <strong>{formatRupees(balancePaise, region)}</strong>
                  </span>
                )}
                <p
                  id="amount-help"
                  className={invalidAmount ? "field-error" : "field-help"}
                  role={invalidAmount ? "alert" : undefined}
                >
                  {t(invalidAmount ? "amountInvalid" : "amountHint")}
                </p>
              </div>

              <div className="amount-input-wrapper">
                <span className={invalidAmount ? "amount-field field-invalid" : "amount-field"}>
                  <span className="rupee-glyph" aria-hidden="true">
                    ₹
                  </span>
                  <input
                    id="amount"
                    ref={amountInput}
                    name="amount"
                    inputMode="decimal"
                    value={amount}
                    aria-invalid={invalidAmount || undefined}
                    aria-describedby="amount-help"
                    onChange={(event) => {
                      setAmount(event.target.value);
                      setInvalidAmount(false);
                    }}
                    required
                  />
                </span>

                <div
                  className="quick-amount-chips"
                  role="group"
                  aria-label="Preset amount shortcuts"
                >
                  {quickAmounts.map((preset) => (
                    <button
                      key={preset}
                      type="button"
                      className={`chip ${toPaise(amount) === toPaise(preset) ? "active" : ""}`}
                      onClick={() => {
                        setAmount(preset);
                        setInvalidAmount(false);
                      }}
                    >
                      ₹{Number(preset).toLocaleString("en-IN")}
                    </button>
                  ))}
                </div>
              </div>
              {exceedsBalance && (
                <p className="balance-caution-note" role="status">
                  <Icon name="alertTriangle" size={15} />
                  <span>{t("amountExceedsBalanceHint")}</span>
                </p>
              )}
            </div>

            {/* Recipient Selection */}
            <div className="form-field">
              <label htmlFor="beneficiary-select">{t("demoRecipient")}</label>
              <select
                id="beneficiary-select"
                name="beneficiary"
                value={beneficiary}
                onChange={(event) => setBeneficiary(event.target.value)}
              >
                <optgroup label="Quick demo scenarios">
                  {Object.entries(beneficiaries).map(([value, label]) => (
                    <option key={value} value={value}>
                      {label}
                    </option>
                  ))}
                </optgroup>
                <optgroup label="Synthetic profile &amp; catalog recipients">
                  {CATALOG_RECIPIENT_IDS.map((id) => (
                    <option key={id} value={id}>
                      {DEMO_RECIPIENT_DIRECTORY[id]?.displayName ?? id}
                    </option>
                  ))}
                </optgroup>
              </select>
            </div>

            {/* Purpose Selection */}
            <div className="form-field">
              <label htmlFor="purpose-select">{t("paymentPurpose")}</label>
              <select
                id="purpose-select"
                name="purpose"
                value={purpose}
                onChange={(event) => setPurpose(event.target.value)}
              >
                {Object.keys(purposes).map((value) => (
                  <option key={value} value={value}>
                    {t(value as keyof typeof purposes)}
                  </option>
                ))}
              </select>
            </div>
          </fieldset>

          {/* Inline Advisory Forecast Strip */}
          <div className={`policy-forecast-banner forecast-${forecastTone}`}>
            <div className="forecast-icon">
              <Icon
                name={
                  forecastTier === 3
                    ? "shieldAlert"
                    : forecastTier === 1
                      ? "alertTriangle"
                      : "shieldCheck"
                }
                size={17}
              />
            </div>
            <div className="forecast-copy">
              <div className="forecast-headline">
                <span className="forecast-badge">What to expect</span>
                <strong>{forecastLabel}</strong>
              </div>
              <p className="field-help">
                {forecastTier === 3
                  ? isFlagged
                    ? "Checking this example should show a blocked payment."
                    : `A review may be needed. Your selected response window is ${reviewDuration} seconds.`
                  : forecastTier === 1
                    ? "You may see a warning and steps to check the recipient."
                    : "Check the payment to see the outcome before you confirm."}
              </p>
            </div>
          </div>

          {error && (
            <p className="notice" role="alert">
              {t(error)}
            </p>
          )}
          {pending && !busy && <p className="form-note">{t("retryDraft")}</p>}

          <div className="composer-submit-bar">
            <button type="submit" className="primary submit-payment-btn" disabled={busy}>
              {busy && <span className="spinner" aria-hidden="true" />}
              {t(busy ? "checkingPayment" : pending ? "retryRequest" : "checkPayment")}
              {!busy && <Icon name="arrow" size={18} />}
            </button>
          </div>
          <div className="sr-only" role="status">
            {busy ? t("checkingPayment") : ""}
          </div>
        </form>
      </section>

      {/* Preset APP Fraud Scenario Strip */}
      <section className="scenarios" aria-labelledby="scenarios-heading">
        <div className="scenarios-header">
          <h2 id="scenarios-heading">{t("tryScenario")}</h2>
          <span className="field-help">
            Select a sample payment pattern to prefill the check above
          </span>
        </div>
        <div className="scenario-list">
          {scenarios.map((scenario) => {
            const selected =
              beneficiary === scenario.beneficiary &&
              toPaise(amount) === toPaise(scenario.amount) &&
              purpose === scenario.purpose;
            const tagTone =
              scenario.tag === "blocked"
                ? "is-danger"
                : scenario.tag === "guardianReview" || scenario.tag === "warning"
                  ? "is-caution"
                  : "is-mint";
            return (
              <button
                className={`scenario ${tagTone}${selected ? " scenario-active" : ""}`}
                type="button"
                key={scenario.title}
                aria-pressed={selected}
                disabled={Boolean(pending)}
                onClick={() => {
                  setBeneficiary(scenario.beneficiary);
                  setAmount(scenario.amount);
                  setPurpose(scenario.purpose);
                  setError(undefined);
                  setInvalidAmount(false);
                }}
              >
                <div className="scenario-meta">
                  <span className="scenario-tag">{t(scenario.tag)}</span>
                  <span className="scenario-amount">
                    ₹{Number(scenario.amount).toLocaleString("en-IN")}
                  </span>
                </div>
                <strong>{t(scenario.title)}</strong>
              </button>
            );
          })}
        </div>
      </section>
    </div>
  );
}

function RecentPaymentsSection({
  token,
  locale,
  refreshKey,
  onOpenHistory,
}: {
  token: string;
  locale: Locale;
  refreshKey: number;
  onOpenHistory?: (paymentId?: string) => void;
}) {
  const t = translator(locale);
  const [recent, setRecent] = useState<PayerPayment[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<ApiError | null>(null);
  const [retryTick, setRetryTick] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setError(null);
    void listPayments(token, { limit: 5, offset: 0 }, controller.signal)
      .then((page) => {
        if (controller.signal.aborted) return;
        setRecent(page.items);
        setLoading(false);
      })
      .catch((err) => {
        if (controller.signal.aborted) return;
        setError(paymentError(err));
        setLoading(false);
      });
    return () => controller.abort();
  }, [token, refreshKey, retryTick]);

  return (
    <section
      className="card workspace-card recent-payments-card"
      aria-labelledby="recent-payments-heading"
    >
      <div className="recent-payments-head">
        <div>
          <p className="eyebrow">{t("historyTitle")}</p>
          <h2 id="recent-payments-heading">{t("recentPayments")}</h2>
          <p className="field-help">{t("recentPaymentsSubtitle")}</p>
        </div>
        <a
          href="/payer/history"
          className="secondary see-all-history-link"
          onClick={(event) => {
            if (
              onOpenHistory &&
              event.button === 0 &&
              !event.metaKey &&
              !event.ctrlKey &&
              !event.shiftKey &&
              !event.altKey
            ) {
              event.preventDefault();
              onOpenHistory();
            }
          }}
        >
          <span>{t("seeAllHistory")}</span>
          <Icon name="arrow" size={15} />
        </a>
      </div>

      {loading ? (
        <div className="session-loading-state recent-loading-box" role="status">
          <span className="spinner" aria-hidden="true" />
          <span>{t("loadingHistory")}</span>
        </div>
      ) : error ? (
        <div className="notice history-error-box" role="alert">
          <p>{t("historyError")}</p>
          <button
            type="button"
            className="secondary"
            onClick={() => setRetryTick((n) => n + 1)}
          >
            <Icon name="refresh" size={15} />
            <span>{t("retryLoad")}</span>
          </button>
        </div>
      ) : recent.length === 0 ? (
        <div className="recent-empty-box" role="status">
          <p>
            <strong>{t("noHistoryYet")}</strong>
          </p>
          <p className="field-help">{t("noHistoryDetail")}</p>
        </div>
      ) : (
        <div className="history-group-list recent-payments-list">
          {recent.map((payment) => (
            <PaymentHistoryRow
              key={payment.id}
              payment={payment}
              locale={locale}
              t={t}
              href={`/payer/history/${encodeURIComponent(payment.id)}`}
              onOpen={(paymentId) => onOpenHistory?.(paymentId)}
              showDate
              compact
            />
          ))}
        </div>
      )}
    </section>
  );
}

export function Payer({
  locale,
  reviewDuration,
  accountId,
  token,
  onOpenHistory,
}: {
  locale: Locale;
  reviewDuration: ReviewDuration;
  accountId: string;
  token: string;
  onOpenHistory?: (paymentId?: string) => void;
}) {
  const [id, setId] = useState(() => {
    const previous = storageRead("sessionStorage", `${payerKey}:${accountId}`);
    return isReference(previous) ? previous : "";
  });
  const [returning, setReturning] = useState(false);
  const [historyRefreshKey, setHistoryRefreshKey] = useState(0);

  function selectPayment(next: string) {
    storageWrite("sessionStorage", `${payerKey}:${accountId}`, next);
    setReturning(!next);
    setId(next);
    setHistoryRefreshKey((n) => n + 1);
  }

  return (
    <div className="payer-home-stack">
      {id ? (
        <PaymentStatus
          key={id}
          role="payer"
          token={token}
          id={id}
          locale={locale}
          onClose={() => selectPayment("")}
          onSelectPayment={selectPayment}
          onPaymentUpdated={() => setHistoryRefreshKey((n) => n + 1)}
          onOpenHistory={onOpenHistory}
        />
      ) : (
        <PaymentForm
          locale={locale}
          onCreated={selectPayment}
          focusHeading={returning}
          reviewDuration={reviewDuration}
          accountId={accountId}
          token={token}
          balanceRefreshKey={historyRefreshKey}
        />
      )}

      <RecentPaymentsSection
        token={token}
        locale={locale}
        refreshKey={historyRefreshKey}
        onOpenHistory={onOpenHistory}
      />
    </div>
  );
}
