import { useEffect, useRef, useState } from "react";
import { purposes } from "../../mocks/scenarios.ts";
import { usePayment } from "../hooks/usePayment.ts";
import type { MessageKey } from "../locales/en.ts";
import { languages, translator } from "../locales/messages.ts";
import type { Locale, Translate } from "../locales/messages.ts";
import { formatRupees } from "../services/demoSession.ts";
import { isRealBackendMode } from "../services/backendMode.ts";
import {
  activateBackupGuardian,
  activateFallback,
  createPaymentAppeal,
  getAccountBalance,
  getBackupGuardianEligibility,
  guardianDecision,
  listPaymentAppeals,
  listPayments,
  payerAction,
  paymentError,
  retryPayment,
  verifyStepUp,
} from "../services/paymentApi.ts";
import type { V5PaymentAppeal } from "../services/paymentApi.ts";
import { terminalStatuses } from "../types/payment.ts";
import type { PayerPayment, PaymentSnapshot, Role, Status } from "../types/payment.ts";
import {
  filterDisplayableReasons,
  getRecipientName,
  translateReasonCode,
} from "../utils/paymentPresentation.ts";
import { getOrCreateRetryKey } from "../utils/timeoutGuidance.ts";
import { Icon } from "./Icon.tsx";
import { PaymentHistoryRow } from "./PaymentHistoryRow.tsx";
import { PaymentSteps } from "./PaymentSteps.tsx";
import { GuardianReviewDetails } from "./GuardianReviewDetails.tsx";
import { RiskBreakdown } from './RiskBreakdown.tsx'
import { TimeoutGuidanceCard } from "./TimeoutGuidanceCard.tsx";

type Copy = readonly [MessageKey, MessageKey];
const labels: Record<Status, Copy> = {
  CREATED: ["createdTitle", "createdDetail"],
  AWAITING_WARNING: ["warningTitle", "warningDetail"],
  AWAITING_STEP_UP: ["stepUpTitle", "stepUpDetail"],
  AWAITING_GUARDIAN: ["waitingTitle", "waitingDetail"],
  AWAITING_FALLBACK_REVIEW: ["fallbackTitle", "fallbackDetail"],
  READY_TO_EXECUTE: ["readyTitle", "readyDetail"],
  EXECUTED: ["executedTitle", "executedDetail"],
  REJECTED: ["rejectedTitle", "rejectedDetail"],
  CANCELLED: ["cancelledTitle", "cancelledDetail"],
  EXPIRED: ["expiredTitle", "expiredDetail"],
  FAILED: ["failedTitle", "failedDetail"],
};

const guardianLabels: Partial<Record<Status, Copy>> = {
  AWAITING_GUARDIAN: ["guardianPendingTitle", "guardianPendingDetail"],
  AWAITING_FALLBACK_REVIEW: ["fallbackTitle", "guardianFallbackDetail"],
  READY_TO_EXECUTE: ["guardianReadyTitle", "guardianReadyDetail"],
  CANCELLED: ["cancelledTitle", "guardianCancelledDetail"],
};

const tiers = ["routineTier", "warningTier", "stepUpTier", "restrictionTier"] as const;
type Action = "confirm" | "cancel" | "warning/acknowledge" | "approve" | "reject";

function useRemaining(deadline: string | null, offset: number) {
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    if (!deadline) return;
    const interval = setInterval(() => setNow(Date.now()), 250);
    return () => clearInterval(interval);
  }, [deadline]);
  return deadline ? Math.max(0, Math.ceil((Date.parse(deadline) - now - offset) / 1_000)) : null;
}

function Reference({ id, t }: { id: string; t: Translate }) {
  const [feedback, setFeedback] = useState<"copied" | "copyFallback">();

  async function copy() {
    try {
      await navigator.clipboard.writeText(id);
      setFeedback("copied");
    } catch {
      setFeedback("copyFallback");
    }
  }

  return (
    <div className="reference">
      <div className="reference-row">
        <div>
          <span className="reference-label">{t("reference")}</span>
          <code>{id}</code>
        </div>
        <button className="text-button copy-ref-btn" type="button" onClick={() => void copy()}>
          <Icon name="copy" size={14} />
          <span>{t("copy")}</span>
        </button>
      </div>
      <div role="status" className="copy-feedback-msg">
        {feedback ? t(feedback) : ""}
      </div>
    </div>
  );
}

export function PaymentStatus({
  role,
  token,
  id,
  locale,
  onClose,
  onSelectPayment,
  onPaymentUpdated,
  onOpenHistory,
}: {
  role: Role;
  token: string;
  id: string;
  locale: Locale;
  onClose: () => void;
  onSelectPayment?: (nextId: string) => void;
  onPaymentUpdated?: (payment: PayerPayment) => void;
  onOpenHistory?: (paymentId?: string) => void;
}) {
  const t = translator(locale);
  const { snapshot, error, checking, accept, refresh } = usePayment(role, token, id);
  const [busy, setBusy] = useState(false);
  const [actionError, setActionError] = useState<{ status: Status; key: MessageKey }>();
  const [appeals, setAppeals] = useState<V5PaymentAppeal[]>([]);
  const [appealReason, setAppealReason] = useState("");
  const [v5StatusNote, setV5StatusNote] = useState("");
  const [v5ErrorNote, setV5ErrorNote] = useState("");
  const [priorRecipientItems, setPriorRecipientItems] = useState<PayerPayment[]>([]);
  const [priorRecipientCount, setPriorRecipientCount] = useState<number | null>(null);
  const [balancePaise, setBalancePaise] = useState<number | null>(null);
  const [actionFeedbackKey, setActionFeedbackKey] = useState<MessageKey>();
  const [reconcilingDeadline, setReconcilingDeadline] = useState(false);
  const [liveBackupEligible, setLiveBackupEligible] = useState(false);

  function acceptSnapshot(next: PaymentSnapshot) {
    accept(next);
    if (role === "payer" && "amount_paise" in next.payment) {
      onPaymentUpdated?.(next.payment);
    }
  }
  const inFlight = useRef(false);
  const heading = useRef<HTMLHeadingElement>(null);
  const checkedDeadline = useRef<string | null>(null);
  const payment = snapshot?.payment;
  const status = payment?.status;
  const deadline = payment?.status === "AWAITING_GUARDIAN" ? payment.guardian_deadline : null;
  const remaining = useRemaining(deadline, snapshot?.serverOffset ?? 0);
  const terminal = status && terminalStatuses.has(status);
  const disconnected = !terminal && Boolean(error);
  const awaitingDeadlineConfirm = status === "AWAITING_GUARDIAN" && remaining === 0;
  const pendingCheck = !terminal && (checking || reconcilingDeadline || awaitingDeadlineConfirm);

  useEffect(() => {
    if (document.activeElement === document.body) heading.current?.focus();
  }, [status]);

  useEffect(() => {
    if (
      remaining === 0 &&
      deadline &&
      !checking &&
      !reconcilingDeadline &&
      !error &&
      !busy &&
      checkedDeadline.current !== deadline
    ) {
      checkedDeadline.current = deadline;
      if (role === "payer" && isRealBackendMode()) {
        setReconcilingDeadline(true);
        void activateFallback(token, id)
          .then((updated) => {
            accept(updated);
            if ("amount_paise" in updated.payment) {
              onPaymentUpdated?.(updated.payment);
            }
          })
          .catch(() => {
            refresh();
            window.setTimeout(() => {
              if (checkedDeadline.current === deadline) {
                checkedDeadline.current = null;
              }
            }, 1_000);
          })
          .finally(() => {
            setReconcilingDeadline(false);
          });
      } else {
        refresh();
        window.setTimeout(() => {
          if (checkedDeadline.current === deadline) {
            checkedDeadline.current = null;
          }
        }, 1_000);
      }
    }
  }, [
    remaining,
    deadline,
    checking,
    reconcilingDeadline,
    error,
    busy,
    role,
    token,
    id,
    accept,
    refresh,
    onPaymentUpdated,
  ]);

  const payerBeneficiaryId =
    role === "payer" && payment && "amount_paise" in payment ? payment.beneficiary_id : null;
  const payerCreatedAt =
    role === "payer" && payment && "amount_paise" in payment ? (payment.created_at ?? null) : null;

  useEffect(() => {
    if (role !== "payer" || !payerBeneficiaryId) {
      setPriorRecipientItems([]);
      setPriorRecipientCount(null);
      return;
    }
    const controller = new AbortController();
    void listPayments(
      token,
      {
        beneficiary_id: payerBeneficiaryId,
        settled_only: true,
        before: payerCreatedAt ?? undefined,
        limit: 5,
      },
      controller.signal,
    )
      .then((page) => {
        if (controller.signal.aborted) return;
        const filtered = payerCreatedAt
          ? page.items
          : page.items.filter((entry) => entry.id !== id);
        const adjustedTotal =
          !payerCreatedAt && page.items.some((entry) => entry.id === id)
            ? Math.max(0, page.totalCount - 1)
            : page.totalCount;
        setPriorRecipientItems(filtered);
        setPriorRecipientCount(adjustedTotal);
      })
      .catch(() => {
        if (controller.signal.aborted) return;
        setPriorRecipientItems([]);
        setPriorRecipientCount(null);
      });
    return () => controller.abort();
  }, [role, token, id, payerBeneficiaryId, payerCreatedAt]);

  useEffect(() => {
    if (role !== "payer") {
      setBalancePaise(null);
      return;
    }
    const controller = new AbortController();
    void getAccountBalance(token, controller.signal).then((res) => {
      if (!controller.signal.aborted && res) {
        setBalancePaise(res.balance_paise);
      }
    });
    return () => controller.abort();
  }, [role, token, status]);

  const assignedGuardianId =
    role === "payer" && payment && "amount_paise" in payment
      ? (payment.assigned_guardian_id ?? null)
      : null;

  useEffect(() => {
    if (role !== "payer" || status !== "AWAITING_GUARDIAN") {
      setLiveBackupEligible(false);
      return;
    }
    const controller = new AbortController();
    void getBackupGuardianEligibility(token, assignedGuardianId, controller.signal).then((res) => {
      if (!controller.signal.aborted) {
        setLiveBackupEligible(res.eligible);
      }
    });
    return () => controller.abort();
  }, [role, token, id, status, assignedGuardianId]);

  const appealEligible =
    isRealBackendMode() && role === "payer" && status === "REJECTED";

  useEffect(() => {
    if (!appealEligible) return;
    let active = true;
    void listPaymentAppeals(token, id)
      .then((rows) => {
        if (active) setAppeals(rows);
      })
      .catch(() => {});
    return () => {
      active = false;
    };
  }, [appealEligible, id, token]);

  async function runStepUp() {
    if (inFlight.current || busy) return;
    inFlight.current = true;
    setBusy(true);
    setV5ErrorNote("");
    setV5StatusNote("");
    try {
      const updated = await verifyStepUp(token, id);
      acceptSnapshot(updated);
      setV5StatusNote("Step-up challenge verified.");
    } catch {
      setV5ErrorNote("Step-up verification failed or expired.");
    } finally {
      inFlight.current = false;
      setBusy(false);
    }
  }

  async function runBackupFailover() {
    if (inFlight.current || busy) return;
    inFlight.current = true;
    setBusy(true);
    setV5ErrorNote("");
    setV5StatusNote("");
    try {
      const updated = await activateBackupGuardian(token, id);
      acceptSnapshot(updated);
      setV5StatusNote("Routed payment review to your enrolled backup guardian.");
    } catch {
      setV5ErrorNote("No active backup guardian enrolled for failover.");
    } finally {
      inFlight.current = false;
      setBusy(false);
    }
  }

  async function submitAppeal() {
    if (inFlight.current || busy || appealReason.trim().length < 5) {
      setV5ErrorNote("Enter an explanation (at least 5 characters) before submitting an appeal.");
      return;
    }
    inFlight.current = true;
    setBusy(true);
    setV5ErrorNote("");
    setV5StatusNote("");
    try {
      const created = await createPaymentAppeal(token, id, { reason: appealReason });
      setAppeals((prev) => [created, ...prev]);
      setAppealReason("");
      setV5StatusNote("Appeal submitted for independent analyst review.");
    } catch {
      setV5ErrorNote("Could not submit appeal for this transaction.");
    } finally {
      inFlight.current = false;
      setBusy(false);
    }
  }

  async function runSafeRetry() {
    if (inFlight.current || busy) return;
    inFlight.current = true;
    setBusy(true);
    setV5ErrorNote("");
    setV5StatusNote("");
    try {
      const child = await retryPayment(token, id, getOrCreateRetryKey(id));
      if ("amount_paise" in child.payment) {
        onPaymentUpdated?.(child.payment);
      }
      if (onSelectPayment) {
        onSelectPayment(child.payment.id);
      } else {
        acceptSnapshot(child);
      }
    } catch {
      setV5ErrorNote(
        "Safe retry unavailable until an analyst approves the appeal (if rejected) or policy permits.",
      );
    } finally {
      inFlight.current = false;
      setBusy(false);
    }
  }

  async function act(action: Action) {
    if (inFlight.current || checking || error || !status) return;
    const guardianAction = action === "approve" || action === "reject";
    if (guardianAction && (remaining === null || remaining === 0)) return;

    inFlight.current = true;
    setBusy(true);
    setActionError(undefined);
    setActionFeedbackKey(undefined);
    try {
      const updated = guardianAction
        ? await guardianDecision(token, id, action)
        : await payerAction(token, id, action);
      acceptSnapshot(updated);
      if (action === "warning/acknowledge") setActionFeedbackKey("feedbackWarningAck");
      else if (action === "confirm") setActionFeedbackKey("feedbackConfirmed");
      else if (action === "cancel") setActionFeedbackKey("feedbackCancelled");
      else if (action === "approve") setActionFeedbackKey("feedbackGuardianApproved");
      else if (action === "reject") setActionFeedbackKey("feedbackGuardianRejected");
    } catch (failure) {
      const err = paymentError(failure);
      setActionError({ status, key: err.key });
      if (err.key !== "insufficientBalance" && err.key !== "safeLockBlocked") {
        refresh();
      }
    } finally {
      inFlight.current = false;
      setBusy(false);
    }
  }

  const disabled = pendingCheck || disconnected || busy;
  const showActions = status && status !== "CREATED" && !terminal;
  const tone =
    disconnected || pendingCheck
      ? "neutral"
      : status === "REJECTED" || status === "FAILED"
        ? "danger"
        : status === "CANCELLED" || status === "EXPIRED"
          ? "neutral"
          : status?.startsWith("AWAITING_")
            ? (payment?.tier === 3 ? "danger" : "caution")
            : "mint";
  const paymentDetails =
    role === "payer" && payment && "amount_paise" in payment ? payment : undefined;
  const isPayerFallback = role === "payer" && status === "AWAITING_FALLBACK_REVIEW";
  const isGuardianTimeout = Boolean(
    status === "AWAITING_FALLBACK_REVIEW" &&
      (payment?.guardian_deadline !== null || paymentDetails?.fallback_activated_at),
  );
  const noGuardian = status === "AWAITING_FALLBACK_REVIEW" && !isGuardianTimeout;
  const [title, description] =
    role === "payer" && isGuardianTimeout
      ? (["timeoutExpiredHeadline", "timeoutExpiredDetail"] as const)
      : noGuardian
        ? (["noGuardianTitle", "noGuardianDetail"] as const)
        : status
          ? role === "guardian"
            ? (guardianLabels[status] ?? labels[status])
            : labels[status]
          : (["checkingStatus", "connecting"] as const);
  const statusDetail =
    role === "payer" && payment?.status === "REJECTED" && !payment.guardian_deadline
      ? "blockedDetail"
      : description;
  const visibleTitle = disconnected ? "unavailable" : pendingCheck ? "checkingStatus" : title;
  const help =
    (status?.startsWith("AWAITING_") && !isPayerFallback) || status === "REJECTED";
  const purpose = paymentDetails?.purpose ?? "";

  const totalDuration = snapshot?.reviewDuration ?? 30;
  const progressRatio =
    remaining !== null ? Math.max(0, Math.min(1, remaining / totalDuration)) : 0;
  const circleCircumference = 2 * Math.PI * 24; // radius = 24
  const strokeOffset = circleCircumference * (1 - progressRatio);

  const statusIcon =
    status === "EXECUTED"
      ? "checkCircle"
      : status === "AWAITING_GUARDIAN"
        ? "clock"
        : status === "REJECTED" || status === "FAILED"
          ? "shieldAlert"
          : status === "AWAITING_FALLBACK_REVIEW"
            ? "lock"
            : "shield";

  return (
    <div className="payer-stage-stack">
      {role === "payer" && <PaymentSteps current={terminal ? 2 : 1} t={t} />}

      <section
        className={`card workspace-card status-card tone-${tone}${role === "guardian" ? " is-guardian-decision" : ""}`}
        aria-labelledby="status-heading"
      >
        {/* Status Banner */}
        <div className="status-hero-head">
          <div className={`symbol ${tone} status-symbol`}>
            <Icon name={statusIcon} size={22} />
          </div>
          <div className="grow">
            <div className="status-eyebrow-row">
              <p className="eyebrow">{t(role === "guardian" ? "guardianInbox" : "status")}</p>
              {payment && !disconnected && !pendingCheck && (
                <span className={`pill ${tone} tier-indicator`}>
                  <span className="dot" />
                  {t(tiers[payment.tier])}
                </span>
              )}
            </div>
            <h2 id="status-heading" tabIndex={-1} ref={heading}>
              {t(visibleTitle)}
            </h2>
            <div role="status" className="status-copy">
              {pendingCheck && (
                <p className="inline-progress">
                  <span className="spinner" aria-hidden="true" />
                  {t(payment ? "checkingStatus" : "connecting")}
                </p>
              )}
              {!pendingCheck && !disconnected && (
                <p>
                  <span className="sr-only">{t(title)}. </span>
                  {t(statusDetail)}
                </p>
              )}
              {(pendingCheck || disconnected) && payment && <p>{t("lastKnown")}</p>}
              {busy && (
                <p className="inline-progress">
                  <span className="spinner" aria-hidden="true" /> {t("sending")}
                </p>
              )}
            </div>
          </div>
        </div>

        {error && (
          <div className="notice">
            <p role="alert">{t(error.key)}</p>
            <button
              className="secondary"
              type="button"
              disabled={checking || busy}
              onClick={refresh}
            >
              {t("retryConnection")}
            </button>
          </div>
        )}
        {actionError && !checking && !error && status === actionError.status && (
          <p className="notice" role="alert">
            {t(actionError.key)}
            {actionError.key !== "insufficientBalance" &&
              actionError.key !== "safeLockBlocked" &&
              ` ${t("actionUnconfirmed")}`}
          </p>
        )}
        {actionFeedbackKey && !actionError && !error && (
          <p className="form-note status-banner action-feedback-banner" role="status">
            {t(actionFeedbackKey)}
          </p>
        )}

        {/* Server-Authoritative Countdown Module */}
        {remaining !== null && !disconnected && (
          <div className={`timer radial-timer-container${remaining <= 10 ? " is-urgent" : ""}`}>
            <div className="radial-timer-visual" aria-hidden="true">
              <svg width="60" height="60" viewBox="0 0 60 60">
                <circle className="ring-track" cx="30" cy="30" r="24" />
                <circle
                  className={`ring-fill ${remaining <= 10 ? "ring-critical" : ""}`}
                  cx="30"
                  cy="30"
                  r="24"
                  strokeDasharray={circleCircumference}
                  strokeDashoffset={strokeOffset}
                />
              </svg>
              <div className="timer-icon-center">
                <Icon name="clock" size={18} />
              </div>
            </div>
            <div className="timer-info-block">
              <strong>{t(remaining === 0 ? "deadlineChecking" : "timeLeft")}</strong>
              <p>{t("deadlineSource")}</p>
            </div>
            <time className="timer-value" dateTime={deadline ?? undefined} aria-hidden="true">
              {Math.floor(remaining / 60)}:{String(remaining % 60).padStart(2, "0")}
            </time>
            <span className="sr-only">
              {t("secondsRemaining")} {remaining}
            </span>
            {snapshot?.reviewDuration && (
              <progress aria-hidden="true" max={snapshot.reviewDuration} value={remaining} />
            )}
          </div>
        )}

        {/* Hold Notice / Rule-Based Timeout Guidance when Review Window Closed */}
        {status === "AWAITING_FALLBACK_REVIEW" && !disconnected && role === "guardian" && (
          <div className="hold-safeguard-banner">
            <Icon name="lock" size={18} />
            <div>
              <strong>Payment remains on hold</strong>
              <p>A timed-out review never approves or executes a transfer automatically.</p>
            </div>
          </div>
        )}

        {isPayerFallback && paymentDetails && !disconnected && (
          <TimeoutGuidanceCard
            key={JSON.stringify([token, paymentDetails.id, paymentDetails.version])}
            token={token}
            payment={paymentDetails}
            locale={locale}
            showHeadlineBanner={false}
            disabled={disabled}
            onFeedback={(key) => setActionFeedbackKey(key)}
            onCurrentPaymentUpdated={(updated) => acceptSnapshot(updated)}
            onRetried={(childSnapshot) => {
              if ("amount_paise" in childSnapshot.payment) {
                onPaymentUpdated?.(childSnapshot.payment);
              }
              if (onSelectPayment) {
                onSelectPayment(childSnapshot.payment.id);
              } else {
                acceptSnapshot(childSnapshot);
              }
            }}
          />
        )}

        {/* Transaction Ready Checklist for Final Payer Confirmation */}
        {status === "READY_TO_EXECUTE" && role === "payer" && (
          <div className="ready-checklist-box">
            <div className="checklist-header">
              <Icon name="shieldCheck" size={18} />
              <strong>Execution Pre-Check Complete</strong>
              {balancePaise !== null && (
                <span className="pill neutral mock-balance-pill">
                  {t("availableMockBalance")}:{" "}
                  <strong>{formatRupees(balancePaise, languages[locale].region)}</strong>
                </span>
              )}
            </div>
            <ul className="checklist-items">
              <li>
                <Icon name="check" size={14} /> Independent review &amp; safety checks cleared
              </li>
              <li>
                <Icon name="check" size={14} /> Safe-Lock status rechecked at confirmation
              </li>
            </ul>
            {paymentDetails && balancePaise !== null && paymentDetails.amount_paise > balancePaise ? (
              <p className="balance-caution-note" role="status">
                <Icon name="alertTriangle" size={15} />
                <span>{t("insufficientBalance")}</span>
              </p>
            ) : (
              <p className="checklist-note">
                Your explicit confirmation is required to complete this simulated payment.
              </p>
            )}
          </div>
        )}

        {/* Payer-Only Transaction Summary Ticket */}
        {paymentDetails && (
          <dl className="payment-details">
            <div>
              <dt>{t("amount")}</dt>
              <dd>{formatRupees(paymentDetails.amount_paise, languages[locale].region)}</dd>
            </div>
            <div>
              <dt>{t("recipient")}</dt>
              <dd>{getRecipientName(paymentDetails)}</dd>
            </div>
            <div>
              <dt>{t("purpose")}</dt>
              <dd>
                {Object.hasOwn(purposes, purpose) ? t(purpose as keyof typeof purposes) : purpose}
              </dd>
            </div>
          </dl>
        )}

        {/* Previous Settled Payments to This Recipient (Payer Familiarity Context) */}
        {paymentDetails && priorRecipientCount !== null && (
          <div className="recipient-familiarity-panel">
            <div className="familiarity-head">
              <div className="familiarity-title-group">
                <Icon name="history" size={16} />
                <h3>{t("previousRecipientTitle")}</h3>
              </div>
              <span className={`pill ${priorRecipientCount > 0 ? "mint" : "neutral"}`}>
                {priorRecipientCount > 0
                  ? `${priorRecipientCount} ${t("statusBadgeExecuted").toLowerCase()}`
                  : "0"}
              </span>
            </div>
            <p className="field-help">
              {priorRecipientCount > 0
                ? `${priorRecipientCount} ${t("previousRecipientFamiliar")}`
                : t("previousRecipientNone")}
            </p>
            {priorRecipientItems.length > 0 && (
              <details className="recipient-familiarity-details">
                <summary>{t("seeAllHistory")}</summary>
                <div className="history-group-list familiarity-list">
                  {priorRecipientItems.map((prior) => (
                    <PaymentHistoryRow
                      key={prior.id}
                      payment={prior}
                      locale={locale}
                      t={t}
                      href={`/payer/history/${encodeURIComponent(prior.id)}`}
                      onOpen={onOpenHistory}
                      showDate
                      compact
                    />
                  ))}
                </div>
              </details>
            )}
          </div>
        )}

        {role === "guardian" && payment && !disconnected && !pendingCheck && (
          <GuardianReviewDetails key={token + payment.id} token={token} id={payment.id} locale={locale} />
        )}
        {paymentDetails && !isPayerFallback && (
          <RiskBreakdown token={token} payment={paymentDetails} locale={locale} />
        )}
        {/* Why It Matters / Reason Codes (for non-fallback states; fallback uses TimeoutGuidanceCard) */}
        {paymentDetails &&
          !isPayerFallback &&
          filterDisplayableReasons(paymentDetails.reason_codes).length > 0 && (
            <div className="risk-context">
              <div className="risk-context-head">
                <Icon name="alertTriangle" size={16} />
                <h3>{t("why")}</h3>
              </div>
              <ul className="reasons">
                {filterDisplayableReasons(paymentDetails.reason_codes).map((code) => (
                  <li key={code}>{translateReasonCode(code, t)}</li>
                ))}
              </ul>
            </div>
          )}

        {help && !disconnected && (
          <details
            className="verify-note"
            open={role === "guardian" && status === "AWAITING_GUARDIAN"}
          >
            <summary>{t("verify")}</summary>
            <p>{t(role === "guardian" ? "guardianVerify" : "payerVerify")}</p>
          </details>
        )}

        {/* Primary Next Action & Safety Controls Dock */}
        <div
          className={`actions decision-action-dock${role === "guardian" ? " is-guardian-dock" : ""}`}
        >
          {showActions && role === "payer" && !isPayerFallback && (
            <>
              {status === "READY_TO_EXECUTE" && (
                <button
                  type="button"
                  className="primary execute-confirm-btn"
                  disabled={disabled}
                  onClick={() => void act("confirm")}
                >
                  {t("confirm")} <Icon name="arrow" size={18} />
                </button>
              )}
              {status === "AWAITING_STEP_UP" && isRealBackendMode() && (
                <button
                  type="button"
                  className="primary"
                  disabled={disabled}
                  onClick={() => void runStepUp()}
                >
                  Complete step-up verification <Icon name="arrow" size={18} />
                </button>
              )}
              {status === "AWAITING_WARNING" && (
                <button
                  type="button"
                  className="primary"
                  disabled={disabled}
                  onClick={() => void act("warning/acknowledge")}
                >
                  {t("acknowledge")} <Icon name="arrow" size={18} />
                </button>
              )}
              {status === "AWAITING_GUARDIAN" && liveBackupEligible && (
                <button
                  type="button"
                  className="secondary"
                  disabled={disabled}
                  onClick={() => void runBackupFailover()}
                >
                  {t("timeoutBackupButton")}
                </button>
              )}
              <button
                type="button"
                className="secondary stop-payment-btn"
                disabled={disabled}
                onClick={() => void act("cancel")}
              >
                <Icon name="xCircle" size={16} />
                {t("stop")}
              </button>
            </>
          )}

          {status === "AWAITING_GUARDIAN" && role === "guardian" && (
            <>
              <button
                type="button"
                className="reject"
                disabled={disabled || remaining === null || remaining === 0}
                onClick={() => void act("reject")}
              >
                <Icon name="xCircle" size={17} />
                {t("reject")}
              </button>
              <button
                type="button"
                className="secondary approve-btn"
                disabled={disabled || remaining === null || remaining === 0}
                onClick={() => void act("approve")}
              >
                <Icon name="checkCircle" size={17} />
                {t("approve")}
              </button>
            </>
          )}

          {role === "guardian" && (
            <button type="button" className="text-button" disabled={busy} onClick={onClose}>
              {t("back")}
            </button>
          )}
          {role === "payer" && error?.status === 404 && (
            <button type="button" className="secondary" disabled={checking} onClick={onClose}>
              {t("clearRequest")}
            </button>
          )}
          {role === "payer" && terminal && (
            <button type="button" className="primary" onClick={onClose}>
              {t("startAnother")} <Icon name="arrow" size={18} />
            </button>
          )}
        </div>

        {v5StatusNote && (
          <p role="status" className="form-note status-banner">
            {v5StatusNote}
          </p>
        )}
        {v5ErrorNote && (
          <p role="alert" className="notice">
            {v5ErrorNote}
          </p>
        )}

        {appealEligible && (
          <div className="enrollment-item appeal-panel">
            <h3>False-Alert Appeal &amp; Safe Retry</h3>
            <p className="field-help">
              If this block or timeout happened on a verified legitimate payment, submit an appeal
              for analyst review or trigger a policy-checked retry.
            </p>
            <label>
              Appeal explanation
              <input
                value={appealReason}
                onChange={(e) => setAppealReason(e.target.value)}
                placeholder="e.g. Verified invoice with supplier offline"
              />
            </label>
            <div className="actions">
              <button
                type="button"
                className="secondary"
                disabled={busy}
                onClick={() => void submitAppeal()}
              >
                Submit false-alert appeal
              </button>
              <button
                type="button"
                className="primary"
                disabled={
                  busy ||
                  (status === "REJECTED" &&
                    !appeals.some((a) => a.status === "APPROVED_RETRY_ELIGIBLE"))
                }
                onClick={() => void runSafeRetry()}
              >
                Safe retry payment
              </button>
            </div>
            {appeals.length > 0 && (
              <ul className="reasons">
                {appeals.map((a) => (
                  <li key={a.appeal_id}>
                    <strong>{a.status}</strong>: {a.reason}
                  </li>
                ))}
              </ul>
            )}
          </div>
        )}

        {payment && role === "guardian" && (
          <div className="guardian-privacy-shield-banner">
            <Icon name="lock" size={16} />
            <span>{t("guardianPrivacy")}</span>
          </div>
        )}

        {payment && <Reference id={payment.id} t={t} />}
      </section>
    </div>
  );
}
