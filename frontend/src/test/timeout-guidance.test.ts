import { beforeEach, describe, expect, it } from "vitest";

import { translator } from "@/locales/messages";
import {
  buildTimeoutGuidance,
  clearRetryKeyCache,
  getOrCreateRetryKey,
} from "@/utils/timeoutGuidance";

describe("Rule-based timeout guidance adviser", () => {
  beforeEach(() => {
    clearRetryKeyCache();
  });

  it("returns null unless authoritative backend status is AWAITING_FALLBACK_REVIEW", () => {
    const t = translator("en");
    expect(
      buildTimeoutGuidance(
        {
          status: "AWAITING_GUARDIAN",
          guardian_deadline: "2026-11-09T10:00:30.000Z",
          reason_codes: ["RC_NEW_BENEFICIARY", "RC_LARGE_DEVIATION"],
        },
        "en",
        t,
      ),
    ).toBeNull();
  });

  it("shows exact Guardian timeout headline when a 30-second deadline expired and distinguishes no-guardian holds", () => {
    const t = translator("en");
    const timedOut = buildTimeoutGuidance(
      {
        status: "AWAITING_FALLBACK_REVIEW",
        guardian_deadline: "2026-11-09T10:00:30.000Z",
        fallback_activated_at: "2026-11-09T10:00:31.000Z",
        reason_codes: ["RC_NEW_BENEFICIARY", "RC_LARGE_DEVIATION"],
      },
      "en",
      t,
    );
    expect(timedOut).not.toBeNull();
    expect(timedOut!.isGuardianTimeout).toBe(true);
    expect(timedOut!.headline).toBe(
      "Your Guardian didn’t respond in time. No money was moved.",
    );

    const unenrolled = buildTimeoutGuidance(
      {
        status: "AWAITING_FALLBACK_REVIEW",
        guardian_deadline: null,
        fallback_activated_at: null,
        reason_codes: ["RC_NEW_BENEFICIARY"],
      },
      "en",
      t,
    );
    expect(unenrolled).not.toBeNull();
    expect(unenrolled!.isGuardianTimeout).toBe(false);
    expect(unenrolled!.headline).toBe(t("noGuardianTitle"));
  });

  it("turns actual backend reason codes into plain-language explanations without inventing signals or labelling scammers", () => {
    const t = translator("en");

    const dual = buildTimeoutGuidance(
      {
        status: "AWAITING_FALLBACK_REVIEW",
        guardian_deadline: "2026-11-09T10:00:30.000Z",
        reason_codes: ["RC_BEHAVIORAL_BASELINE_DEVIATION", "RC_NEW_BENEFICIARY"],
      },
      "en",
      t,
    )!;
    expect(dual.explanation).toBe(
      "This is a new recipient, and the amount is higher than your usual payments.",
    );
    expect(dual.activeSignals).toEqual(["new_recipient", "high_amount"]);

    const single = buildTimeoutGuidance(
      {
        status: "AWAITING_FALLBACK_REVIEW",
        guardian_deadline: "2026-11-09T10:00:30.000Z",
        reason_codes: ["RC_NEW_BENEFICIARY"],
      },
      "en",
      t,
    )!;
    expect(single.explanation).toBe("This is a new recipient.");

    const neutral = buildTimeoutGuidance(
      {
        status: "AWAITING_FALLBACK_REVIEW",
        guardian_deadline: "2026-11-09T10:00:30.000Z",
        reason_codes: ["RETRY_OF_PARENT", "RC_ADVISORY_SCORE_UNAVAILABLE"],
      },
      "en",
      t,
    )!;
    expect(neutral.activeSignals).toEqual([]);
    expect(neutral.explanation).toBe(t("timeoutNeutralFallback"));

    const allCodes = [
      "RC_NEW_BENEFICIARY",
      "RC_LARGE_DEVIATION",
      "RC_COERCION_PURPOSE",
      "RC_ADVISORY_VELOCITY_STRUCTURING",
      "RC_ADVISORY_MULE_GRAPH_PROXIMITY",
      "RC_COLD_START_UNVERIFIED_HISTORY",
      "RC_CUSTOMER_ALERT_PREFERENCE",
      "RC_ADVISORY_SCORE_ELEVATED",
    ];
    const combined = buildTimeoutGuidance(
      {
        status: "AWAITING_FALLBACK_REVIEW",
        guardian_deadline: "2026-11-09T10:00:30.000Z",
        reason_codes: allCodes,
      },
      "en",
      t,
    )!;
    const lower = `${combined.headline} ${combined.detail} ${combined.explanation} ${combined.nextSteps.join(" ")}`.toLowerCase();
    expect(lower).not.toContain("scammer");
    expect(lower).not.toContain("fraudster");
    expect(lower).not.toContain("scam");
    expect(combined.adviserKind).toBe("rule_based");
    expect(combined.canApprove).toBe(false);
    expect(combined.canReject).toBe(false);
    expect(combined.canRelease).toBe(false);
    expect(combined.canExecute).toBe(false);
  });

  it("supports localized rule-based timeout guidance across English, Kannada, Hindi, and Telugu", () => {
    for (const locale of ["en", "kn", "hi", "te"] as const) {
      const t = translator(locale);
      const res = buildTimeoutGuidance(
        {
          status: "AWAITING_FALLBACK_REVIEW",
          guardian_deadline: "2026-11-09T10:00:30.000Z",
          reason_codes: ["RC_NEW_BENEFICIARY", "RC_LARGE_DEVIATION"],
        },
        locale,
        t,
      )!;
      expect(res.headline.length).toBeGreaterThan(5);
      expect(res.explanation.length).toBeGreaterThan(10);
      expect(res.nextSteps[0].length).toBeGreaterThan(10);
      expect(res.nextSteps[1].length).toBeGreaterThan(10);
    }
  });

  it("allocates a fresh retry idempotency key per held payment and reuses it across repeated taps", () => {
    const keyA1 = getOrCreateRetryKey("pg_hold_alpha");
    const keyA2 = getOrCreateRetryKey("pg_hold_alpha");
    const keyB1 = getOrCreateRetryKey("pg_hold_beta");

    expect(keyA1).toBe(keyA2);
    expect(keyA1).not.toBe(keyB1);
    expect(keyA1.startsWith("retry:pg_hold_alpha:")).toBe(true);
    expect(keyB1.startsWith("retry:pg_hold_beta:")).toBe(true);
  });
});
