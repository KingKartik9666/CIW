// "Finance approvals" for the finance head (REQ-GEN-14; PRD screen CI-S13): the refund and
// reversal requests the person may decide (note 013 W-08), each one's detail, and Approve or
// Reject (REQ-GEN-04, D-07). The API decides who may decide and whether a note is needed
// (W-09); this file sends what the person chose and shows what the API answers (PC1).
"use strict";

const LEDGER_PAGE = "/app/accounts-officer/fee-ledger";

// A payment's status in words (browser run 1, F11), one for each status the API can return
// (REQ-FIN-10; PC10: a test pins the keys to the server's PaymentStatus). The same words as
// on Payment matching.
const STATUS_WORDS = {
  imported: "Imported",
  matched: "Matched",
  receipted: "Receipted",
  in_queue: "In the queue",
  waiting_for_guardian: "Waiting for the guardian",
  not_a_fee: "Not a fee",
  reversed: "Reversed",
};

// A refund request's status in words (browser run 3, C04), one for each status the API can
// return (REQ-FIN-15; PC10: a test pins the keys to the server's RefundStatus).
const REFUND_STATUS_WORDS = {
  requested: "Requested",
  approved: "Approved",
  rejected: "Rejected",
};

// The colour word of each status (app.css, data-tone): one of ok, wait, bad, info, quiet.
// The status only picks a key of this table, so no API value reaches an attribute
// (campus/web/CLAUDE.md). test_ui_fin.py pins the keys to the server's PaymentStatus and
// RefundStatus, the keys of the two tables above.
const TONE = {
  imported: "wait",
  matched: "ok",
  receipted: "ok",
  in_queue: "wait",
  waiting_for_guardian: "wait",
  not_a_fee: "quiet",
  reversed: "bad",
  requested: "wait",
  approved: "ok",
  rejected: "bad",
};

// The words for the approval kinds finance asks this role to decide. Another kind is shown
// by its own name, with no detail.
const KIND_NAMES = {
  refund: "Refund request",
  reversal: "Reversal of a receipted payment",
};

// The read that gives the detail of each kind (note 013 A-2, A-3).
const DETAIL_PATHS = {
  refund: (id) => `/refunds/${id}`,
  reversal: (id) => `/payments/${id}`,
};

document.addEventListener("alpine:init", () => {
  Alpine.data("financeHeadApprovals", () => ({
    ...Campus.part(), // the requests waiting for the person's decision
    // What the person's role may do, from GET /me (PC1): the API checks again. `known` is
    // false until /me answers, so no sentence about the role is shown before then.
    can: { known: false, decide: false },
    items: [],
    next: null, // the cursor of the next page
    chosen: null, // the request opened
    detail: { ...Campus.part(), item: null }, // its refund or payment
    decision: { ...Campus.form(), note: "" },

    init() {
      return this.show();
    },

    show() {
      return Campus.fill(this, async () => {
        const permissions = (await Campus.currentUser()).permissions;
        this.can = { known: true, decide: "finance.approve" in permissions };
        const page = await Campus.api("GET", this.listPath(null));
        this.items = page.items;
        this.next = page.next_cursor;
        return this.items.length > 0;
      });
    },

    more() {
      return Campus.fill(this, async () => {
        const page = await Campus.api("GET", this.listPath(this.next));
        this.items = [...this.items, ...page.items];
        this.next = page.next_cursor;
        return true;
      });
    },

    // Only pending requests are listed (W-08, K-44 R24), oldest first.
    listPath(cursor) {
      const query = new URLSearchParams({ status: "pending", page_size: "100" });
      if (cursor) query.append("cursor", cursor);
      return "/approvals?" + query;
    },

    open(row) {
      this.chosen = row;
      this.decision.note = "";
      this.decision.error = "";
      this.decision.done = "";
      return Campus.fill(this.detail, async () => {
        this.detail.item = null;
        if (!(row.kind in DETAIL_PATHS)) return false;
        this.detail.item = await Campus.api("GET", DETAIL_PATHS[row.kind](row.object_id));
        return true;
      });
    },

    // Approve or reject, with the note as typed. When the request was decided or changed
    // meanwhile, the list is read again so the person sees it as it is now.
    decide(choice) {
      return Campus.send(this.decision, async () => {
        const json = { decision: choice, note: this.decision.note };
        const name = this.kindName(this.chosen);
        try {
          await Campus.api("POST", `/approvals/${this.chosen.id}/decision`, { json });
        } catch (error) {
          if (error.status === 409) await this.afterDecision();
          throw error;
        }
        this.decision.note = "";
        await this.afterDecision();
        return `${name} ${choice === "approve" ? "approved" : "rejected"}.`;
      });
    },

    afterDecision() {
      this.chosen = null;
      this.detail.item = null;
      return this.show();
    },

    kindName(row) {
      return KIND_NAMES[row.kind] ?? row.kind;
    },

    // The student's ledger once enrolled, else the plan (note 013 A-4, PC4).
    refundLink() {
      const refund = this.detail.item;
      const key = refund.student_id ? { student: refund.student_id } : { plan: refund.fee_plan_id };
      return Campus.link(LEDGER_PAGE, key);
    },

    planLink(allocation) {
      return Campus.link(LEDGER_PAGE, { plan: allocation.fee_plan_id });
    },

    statusText(payment) {
      return STATUS_WORDS[payment.status] ?? payment.status;
    },

    refundStatusText(refund) {
      return REFUND_STATUS_WORDS[refund.status] ?? refund.status;
    },

    // A status's colour word from TONE; "" for a status the table does not hold.
    tone(item) {
      return Object.hasOwn(TONE, item.status) ? TONE[item.status] : "";
    },

    rupees(text) {
      return Campus.rupees(text);
    },

    shortTime(text) {
      return Campus.shortTime(text);
    },
  }));
});
