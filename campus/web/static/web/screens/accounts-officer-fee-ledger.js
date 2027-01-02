// "Fee ledger" for the accounts officer (REQ-GEN-14; PRD section 4, Accounts officer): find a
// fee plan, then the student's ledger (REQ-FIN-17) or, before enrolment, the plan; the plan's
// refund requests; and two requests for the finance head to decide: a reversal of a receipted
// payment (REQ-FIN-14) and a refund (REQ-FIN-15). The API decides every rule and refusal;
// this file sends what the person chose and shows what the API answers (PC1).
"use strict";

// A payment's status in words (browser run 1, F11), one for each status the API can return
// (REQ-FIN-10), then an instalment's and a refund request's (REQ-FIN-15) (browser run 2,
// B15). PC10: a test pins the keys to the server's PaymentStatus, InstalmentStatus and
// RefundStatus. The same words as on Payment matching.
const STATUS_WORDS = {
  imported: "Imported",
  matched: "Matched",
  receipted: "Receipted",
  in_queue: "In the queue",
  waiting_for_guardian: "Waiting for the guardian",
  not_a_fee: "Not a fee",
  reversed: "Reversed",
  open: "Open",
  paid: "Paid",
  requested: "Requested",
  approved: "Approved",
  rejected: "Rejected",
};

// The colour word of each status (app.css, data-tone): one of ok, wait, bad, info, quiet.
// The status only picks a key of this table, so no API value reaches an attribute
// (campus/web/CLAUDE.md). test_ui_fin.py pins the keys to the same server statuses as STATUS_WORDS.
const TONE = {
  imported: "wait",
  matched: "ok",
  receipted: "ok",
  in_queue: "wait",
  waiting_for_guardian: "wait",
  not_a_fee: "quiet",
  reversed: "bad",
  open: "wait",
  paid: "ok",
  requested: "wait",
  approved: "ok",
  rejected: "bad",
};

document.addEventListener("alpine:init", () => {
  Alpine.data("accountsOfficerFeeLedger", () => ({
    ...Campus.part(), // the plan opened, with its ledger once the student is enrolled
    // What the person's role may do, from GET /me (PC1): the API checks again.
    can: { reverse: false, refund: false },
    search: { state: "", error: "", q: "", items: [], next: null },
    plan: null, // GET /fee-plans/{id}: names, student number, figures, instalments
    ledger: null, // GET /students/{id}/ledger; null before enrolment
    refunds: { items: [], next: null }, // the plan's refund requests, oldest first
    reversal: { ...Campus.form(), allocation: null, reason: "" },
    refund: { ...Campus.form(), amount: "", reason: "" },

    // A page address may name a student or a plan (PC4): ?student=<id> or ?plan=<id>.
    init() {
      return Campus.fill(this, async () => {
        const permissions = (await Campus.currentUser()).permissions;
        this.can = {
          reverse: "finance.edit" in permissions,
          refund: "refunds.request" in permissions,
        };
        if (Campus.query("student")) return this.readStudent(Campus.query("student"));
        if (Campus.query("plan")) return this.readPlan(Campus.query("plan"));
        return false; // nothing opened yet: the page waits for a search
      });
    },

    find() {
      return Campus.fill(this.search, async () => {
        const page = await Campus.api("GET", this.searchPath(null));
        this.search.items = page.items;
        this.search.next = page.next_cursor;
        return page.items.length > 0;
      });
    },

    findMore() {
      return Campus.fill(this.search, async () => {
        const page = await Campus.api("GET", this.searchPath(this.search.next));
        this.search.items = [...this.search.items, ...page.items];
        this.search.next = page.next_cursor;
        return true;
      });
    },

    searchPath(cursor) {
      const query = new URLSearchParams({ q: this.search.q, page_size: "100" });
      if (cursor) query.append("cursor", cursor);
      return "/fee-plans?" + query;
    },

    // A student has a ledger; an applicant before enrolment has the plan only.
    openFound(found) {
      return Campus.fill(this, () =>
        found.student_id ? this.readStudent(found.student_id) : this.readPlan(found.fee_plan_id),
      );
    },

    // Opened again after a request, so the page shows the API's state.
    reopen() {
      return Campus.fill(this, () =>
        this.ledger ? this.readStudent(this.ledger.student_id) : this.readPlan(this.plan.fee_plan_id),
      );
    },

    // The ledger first: it names the plan, whose read gives the names (D-01). A key may come
    // from the page address, so it is encoded as one part of the path. The ledger's rows name
    // their instalments from the plan, so both are read first and shown together (F03).
    async readStudent(studentId) {
      const ledger = await Campus.api("GET", `/students/${encodeURIComponent(studentId)}/ledger`);
      const plan = await Campus.api("GET", `/fee-plans/${ledger.fee_plan_id}`);
      this.showBoth(plan, ledger);
      await this.readRefunds();
      return true;
    },

    async readPlan(feePlanId) {
      const plan = await Campus.api("GET", `/fee-plans/${encodeURIComponent(feePlanId)}`);
      const ledger = plan.student_id
        ? await Campus.api("GET", `/students/${plan.student_id}/ledger`)
        : null;
      this.showBoth(plan, ledger);
      await this.readRefunds();
      return true;
    },

    // The plan before the ledger, with no wait between them.
    showBoth(plan, ledger) {
      this.plan = plan;
      this.ledger = ledger;
    },

    async readRefunds() {
      const page = await Campus.api("GET", this.refundsPath(null));
      this.refunds = { items: page.items, next: page.next_cursor };
    },

    moreRefunds() {
      return Campus.fill(this, async () => {
        const page = await Campus.api("GET", this.refundsPath(this.refunds.next));
        this.refunds = { items: [...this.refunds.items, ...page.items], next: page.next_cursor };
        return true;
      });
    },

    refundsPath(cursor) {
      const query = new URLSearchParams({ fee_plan_id: this.plan.fee_plan_id, page_size: "100" });
      if (cursor) query.append("cursor", cursor);
      return "/refunds?" + query;
    },

    // "Request a reversal" on one allocation row (OQ9 B): the API refuses the wrong ones.
    askReversal(allocation) {
      this.reversal.allocation = allocation;
      this.reversal.reason = "";
      this.reversal.error = "";
      this.reversal.done = "";
    },

    // Before sending (browser run 3, C08): the route needs a reason (REQ-GEN-07), so while it
    // is blank nothing is sent and the form says so, as the refund form does.
    async requestReversal() {
      if (this.reversal.reason.trim() === "") {
        this.reversal.done = "";
        this.reversal.error = "Still to fill in: reason.";
        return;
      }
      return Campus.send(this.reversal, async () => {
        const path = `/allocations/${this.reversal.allocation.id}/reversal`;
        await Campus.api("POST", path, { json: { reason: this.reversal.reason } });
        this.reversal.allocation = null;
        await this.reopen();
        return "Reversal requested. The finance head decides it.";
      });
    },

    // Before sending (browser run 3, C08): the amount is the one field the route requires, so
    // while it is blank nothing is sent and the form says so, as the admissions board does.
    async requestRefund() {
      if (this.refund.amount.trim() === "") {
        this.refund.done = "";
        this.refund.error = "Still to fill in: amount.";
        return;
      }
      return Campus.send(this.refund, async () => {
        const json = {
          fee_plan_id: this.plan.fee_plan_id,
          amount: this.refund.amount,
          reason: this.refund.reason,
        };
        const requested = await Campus.api("POST", "/refunds", { json });
        this.refund.amount = "";
        this.refund.reason = "";
        await this.readRefunds();
        return `Refund of ${Campus.rupees(requested.amount)} requested. It waits for the finance head's approval.`;
      });
    },

    // The applicant first, then the guardians (D-01); the student number once enrolled.
    planText() {
      const plan = this.plan;
      const student = plan.student_no || "not enrolled yet"; // the API gives "" before enrolment
      return `${plan.application_no}, ${student}: ${plan.payer_names.join(", ")}`;
    },

    foundText(found) {
      const student = found.student_no || "not enrolled yet";
      return `${found.application_no}, ${student}: ${found.payer_names.join(", ")}`;
    },

    // An allocation names its instalment by id; a row without one is credit (L51). The words
    // start a table cell, so they begin with a capital (browser run 2, B15).
    instalmentName(instalmentId) {
      if (instalmentId === null) return "Credit on the student's account";
      const instalment = this.plan.instalments.find((each) => each.id === instalmentId);
      return instalment ? `Instalment ${instalment.number}` : "An instalment of another plan";
    },

    statusText(payment) {
      return STATUS_WORDS[payment.status] ?? payment.status;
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
