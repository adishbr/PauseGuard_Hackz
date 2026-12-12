import { describe, expect, it } from "vitest";

import { translator } from "@/locales/messages";
import type { PayerPayment } from "@/types/payment";
import {
  describeDebitOutcome,
  groupPaymentsByDate,
  PAYER_STATUS_META,
} from "@/utils/paymentPresentation";
import { resolveRecipientDisplayName } from "@/utils/recipients";

function makePayment(overrides: Partial<PayerPayment> = {}): PayerPayment {
  return {
    id: "pg_demo_sl_0008",
    status: "EXECUTED",
    tier: 0,
    guardian_deadline: null,
    amount_paise: 184_500,
    beneficiary_id: "ben_demo_freshmart_groceries",
    purpose: "purchase",
    direction: "SENT",
    risk_score: 5,
    reason_codes: [],
    version: 2,
    created_at: "2026-11-08T14:20:00.000Z",
    confirmed_at: "2026-11-08T14:20:12.000Z",
    debited_amount_paise: 184_500,
    is_synthetic: true,
    provenance: "synthetic_90d_history_seed",
    ...overrides,
  };
}

describe("Payment history & detail presentation invariants", () => {
  it("maps every canonical V2 status and translates history labels across all 4 locales", () => {
    expect(Object.keys(PAYER_STATUS_META)).toHaveLength(11);
    for (const locale of ["en", "kn", "hi", "te"] as const) {
      const t = translator(locale);
      expect(t("historyTitle").length).toBeGreaterThan(0);
      expect(t("recentPayments").length).toBeGreaterThan(0);
      expect(t("previousRecipientTitle").length).toBeGreaterThan(0);
    }
  });

  it("distinguishes executed debits, pending zero-debits, stopped zero-debits, and unknown legacy outcomes", () => {
    const t = translator("en");

    const settled = describeDebitOutcome(makePayment(), "en", t);
    expect(settled.tone).toBe("mint");
    expect(settled.headline).toContain("₹1,845.00");

    const pending = describeDebitOutcome(
      makePayment({ status: "AWAITING_GUARDIAN", debited_amount_paise: 0, confirmed_at: null }),
      "en",
      t,
    );
    expect(pending.tone).toBe("caution");
    expect(pending.headline).toContain("₹0.00");

    const rejected = describeDebitOutcome(
      makePayment({ status: "REJECTED", debited_amount_paise: 0, confirmed_at: null }),
      "en",
      t,
    );
    expect(rejected.tone).toBe("danger");
    expect(rejected.headline).toContain("₹0.00");

    const legacyUnknown = describeDebitOutcome(
      makePayment({ status: "EXECUTED", debited_amount_paise: null, confirmed_at: null }),
      "en",
      t,
    );
    expect(legacyUnknown.tone).toBe("neutral");
    expect(legacyUnknown.headline).toBe(t("debitedLegacyUnknown"));
  });

  it("groups entries by date and handles missing legacy timestamps honestly", () => {
    const t = translator("en");
    const groups = groupPaymentsByDate(
      [
        makePayment({ id: "pg_a", created_at: "2026-11-08T16:00:00.000Z" }),
        makePayment({ id: "pg_b", created_at: "2026-11-08T09:00:00.000Z" }),
        makePayment({ id: "pg_legacy", created_at: null }),
      ],
      "en",
      t,
    );
    expect(groups.length).toBe(2);
    expect(groups[0]?.items.map((i) => i.id)).toEqual(["pg_a", "pg_b"]);
    expect(groups[1]?.dateKey).toBe("unrecorded");
    expect(groups[1]?.heading).toBe(t("timestampUnavailable"));
  });

  it("resolves catalog and scenario recipient display names cleanly", () => {
    expect(resolveRecipientDisplayName("ben_demo_elm_landlord")).toBe("Elm Residency Rentals");
    expect(resolveRecipientDisplayName("merchant_familiar")).toBe("Cedar Café");
    expect(resolveRecipientDisplayName("ben_custom_bakery")).toBe("Custom Bakery");
  });
});
