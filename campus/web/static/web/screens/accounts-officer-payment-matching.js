// "Payment matching" for the accounts officer (REQ-GEN-14; PRD screen CI-S3): the unmatched
// bank lines, the candidates of a line with their reasons, and the fee plan; the officer
// matches, splits, marks "not a fee" or waits for the guardian (REQ-FIN-09), and imports a
// bank statement (REQ-FIN-04). The API decides every rule and every refusal; this file sends
// what the person chose and shows what the API answers (campus/web/CLAUDE.md, PC1).
"use strict";

// The filters of GET /payments (note 013 W-11), in the order they are sent.
const PAYMENT_FILTERS = [
  "value_date_from",
  "value_date_to",
  "amount_min",
  "amount_max",
  "min_score",
  "age_min",
];

// A payment's status in words (browser run 1, F11), one for each status the API can return
// (REQ-FIN-10), then an instalment's, which the fee plan shows (browser run 2, B15). PC10: a
// test pins the keys to the server's PaymentStatus and InstalmentStatus.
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
};

document.addEventListener("alpine:init", () => {
  Alpine.data("accountsOfficerPaymentMatching", () => ({
    ...Campus.part(), // the bank lines
    // What the person's role may do, from GET /me (PC1): the API checks again. `known` is
    // false until /me answers, so no sentence about the role is shown before then.
    can: { known: false, edit: false, import: false, contact: false },
    filters: Object.fromEntries(PAYMENT_FILTERS.map((name) => [name, ""])),
    filtered: false, // whether the lines shown were read with a filter
    lines: [],
    next: null, // the cursor of the next page of lines
    lastImport: "", // created_at of the last statement import; "" when there is none

    // The chosen line and what the officer typed for it.
    selected: null,
    amount: "", // "Amount to allocate", as typed
    note: "",
    // The instalment Match allocates to: the chosen candidate's, or one the officer picked
    // in a plan found by "Search student" ({instalment_id, label}); null before either.
    target: null,
    candidates: { ...Campus.part(), items: [] },
    plan: { ...Campus.part(), item: null }, // the fee plan shown on the right
    search: { state: "", error: "", q: "", items: [], next: null }, // "Search student"
    // The parts of a split: {kind: "instalment" or "credit", id, label, amount as typed}.
    parts: [],
    // The Idempotency-Key of the officer's allocation (TR-API-04): made when a line is
    // chosen, kept while a refused allocation is retried (a refusal undoes the key), and
    // replaced after a receipt.
    key: "",
    act: Campus.form(), // the state of the line's actions; its words show beside them
    // After a match: whether the student is enrolled yet (D-11, OQ13 A).
    enrolment: { ...Campus.part(), planId: null, text: "" },
    // The guardians of the shown plan's application, to call outside the app (W-10, OQ7 B).
    contact: { ...Campus.part(), open: false, guardians: [] },

    init() {
      return this.show();
    },

    // The unmatched lines: in the queue or waiting for the guardian (W-11 `unmatched`).
    show() {
      return Campus.fill(this, async () => {
        const permissions = (await Campus.currentUser()).permissions;
        this.can = {
          known: true,
          edit: "finance.edit" in permissions,
          import: "bank_statements.import" in permissions,
          contact: "guardian_contacts" in permissions,
        };
        const page = await Campus.api("GET", this.linesPath(null));
        this.lines = page.items;
        this.next = page.next_cursor;
        this.filtered = PAYMENT_FILTERS.some((name) => this.filters[name] !== "");
        if (this.lines.length === 0 && !this.filtered) this.lastImport = await this.readLastImport();
        return this.lines.length > 0;
      });
    },

    // "Show more": the next page, after the lines already shown (PC9).
    more() {
      return Campus.fill(this, async () => {
        const page = await Campus.api("GET", this.linesPath(this.next));
        this.lines = [...this.lines, ...page.items];
        this.next = page.next_cursor;
        return true;
      });
    },

    // GET /payments with the filters the person typed; a blank filter is left out (PC11).
    linesPath(cursor) {
      const query = new URLSearchParams({ status: "unmatched" });
      for (const name of PAYMENT_FILTERS) {
        if (this.filters[name] !== "") query.append(name, this.filters[name]);
      }
      query.append("page_size", "100");
      if (cursor) query.append("cursor", cursor);
      return "/payments?" + query;
    },

    // The statement list is oldest first, so the last import is on its last page (OQ6 A).
    async readLastImport() {
      let last = "";
      let cursor = null;
      do {
        const query = new URLSearchParams({ page_size: "100" });
        if (cursor) query.append("cursor", cursor);
        const page = await Campus.api("GET", "/bank-statements?" + query);
        if (page.items.length > 0) last = page.items[page.items.length - 1].created_at;
        cursor = page.next_cursor;
      } while (cursor);
      return last;
    },

    emptyText() {
      if (this.filtered) return "No unmatched bank line matches these filters.";
      const last = this.lastImport
        ? "Last import " + Campus.shortTime(this.lastImport)
        : "No statement has been imported yet.";
      return "All payments are matched. " + last;
    },

    amountText(line) {
      return Campus.rupees(line.amount);
    },

    statusText(line) {
      return STATUS_WORDS[line.status] ?? line.status;
    },

    // A status's colour word from TONE; "" for a status the table does not hold.
    tone(item) {
      return Object.hasOwn(TONE, item.status) ? TONE[item.status] : "";
    },

    // Choose a line: its candidates, best first as the API ranks them, and the first one's
    // fee plan. "Amount to allocate" starts as a copy of the line's amount (OQ8 A). The last
    // action's refusal or receipt was for another line, so its words are cleared.
    select(line) {
      this.selected = line;
      this.amount = line.amount;
      this.note = "";
      this.target = null;
      this.parts = [];
      this.key = Campus.newKey();
      this.act.error = "";
      this.act.done = "";
      this.plan.state = "empty"; // until a candidate is chosen
      return Campus.fill(this.candidates, async () => {
        this.candidates.items = [];
        this.candidates.items = await Campus.api("GET", `/payments/${line.id}/candidates`);
        if (this.candidates.items.length === 0) return false;
        await this.choose(this.candidates.items[0]);
        return true;
      });
    },

    // Keys for long queues (OQ12 A): they only choose the next or the previous line.
    nextLine() {
      const at = this.lines.indexOf(this.selected);
      return this.select(this.lines[Math.min(at + 1, this.lines.length - 1)]);
    },

    previousLine() {
      const at = this.lines.indexOf(this.selected);
      return this.select(this.lines[Math.max(at - 1, 0)]);
    },

    async choose(candidate) {
      this.target = {
        instalment_id: candidate.instalment_id,
        label: `${candidate.application_no}, instalment ${candidate.instalment_number}`,
      };
      this.startAmount();
      this.allocationChanged(); // at the press, before the plan is read (D09)
      await this.openPlan(candidate.fee_plan_id);
    },

    openPlan(feePlanId) {
      this.contact.open = false;
      return Campus.fill(this.plan, async () => {
        this.plan.item = await Campus.api("GET", `/fee-plans/${feePlanId}`);
        return true;
      });
    },

    // "Search student": fee plans by name, application number or student number.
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

    // A plan found by "Search student": the officer picks its instalment (OQ8 A).
    openFound(found) {
      this.target = null;
      this.allocationChanged();
      return this.openPlan(found.fee_plan_id);
    },

    pick(instalment) {
      this.target = {
        instalment_id: instalment.id,
        label: `${this.plan.item.application_no}, instalment ${instalment.number}`,
      };
      this.startAmount();
      this.allocationChanged();
    },

    // Match and Split share one message line (browser run 4, D09): a refusal or a receipt was
    // for the allocation as it was, so a change to it clears the words.
    allocationChanged() {
      this.act.error = "";
      this.act.done = "";
    },

    // "Amount to allocate" for a chosen instalment (browser run 3, C07): the payment's own
    // amount, a copy of a shown value (OQ8 A), because Match places the whole payment
    // (REQ-FIN-12); Split places it in parts. The API still checks (REQ-FIN-11).
    startAmount() {
      this.amount = this.selected.amount;
    },

    // Before Match or Split sends (browser run 2, B15): which amounts are still blank, in
    // words; when there are any, nothing is sent and the line says which.
    stillToFill(missing) {
      if (missing.length === 0) return false;
      this.act.done = "";
      this.act.error = `Still to fill: ${missing.join("; ")}.`;
      return true;
    },

    // "Match": the whole "Amount to allocate" to the chosen instalment.
    async match() {
      if (this.stillToFill(this.amount.trim() === "" ? ["the amount to allocate"] : [])) return;
      return this.allocate([{ instalment_id: this.target.instalment_id, amount: this.amount }], []);
    },

    // "Split": every part as typed. The API checks that they add up (REQ-FIN-12).
    async split() {
      const blank = this.parts.filter((part) => part.amount.trim() === "");
      if (this.stillToFill(blank.map((part) => `the amount for ${part.label}`))) return;
      const allocations = this.parts
        .filter((part) => part.kind === "instalment")
        .map((part) => ({ instalment_id: part.id, amount: part.amount }));
      const credit = this.parts
        .filter((part) => part.kind === "credit")
        .map((part) => ({ fee_plan_id: part.id, amount: part.amount }));
      return this.allocate(allocations, credit);
    },

    addInstalment(instalment) {
      const label = `${this.plan.item.application_no}, instalment ${instalment.number}`;
      this.parts.push({ kind: "instalment", id: instalment.id, label, amount: "" });
      this.allocationChanged();
    },

    // Money kept on the student's account (L51).
    addCredit() {
      const label = `${this.plan.item.application_no}, credit on the student's account`;
      this.parts.push({ kind: "credit", id: this.plan.item.fee_plan_id, label, amount: "" });
      this.allocationChanged();
    },

    removePart(index) {
      this.parts.splice(index, 1);
      this.allocationChanged();
    },

    allocate(allocations, credit) {
      return Campus.send(this.act, async () => {
        const path = `/payments/${this.selected.id}/allocations`;
        const json = { allocations, credit, note: this.note };
        const receipt = await Campus.api("POST", path, { json, idempotencyKey: this.key });
        this.key = Campus.newKey();
        this.enrolment.planId = null;
        this.enrolment.text = "";
        // Enrolment follows the first instalment's payment, through the worker (D-11).
        if (receipt.events.includes("first_instalment_paid")) {
          this.enrolment.planId = receipt.allocations[0].fee_plan_id;
          await this.checkEnrolment();
        }
        await this.afterAction();
        return `Receipt ${receipt.receipt_number} created.`;
      });
    },

    // "Check again": the plan has a student number once the student is enrolled.
    checkEnrolment() {
      return Campus.fill(this.enrolment, async () => {
        const plan = await Campus.api("GET", `/fee-plans/${this.enrolment.planId}`);
        this.enrolment.text = plan.student_no
          ? `${plan.payer_names[0]} is enrolled as ${plan.student_no}.`
          : "Enrolment follows once the payment has been processed.";
        return true;
      });
    },

    notAFee() {
      return this.decide("not-a-fee", "Marked as not a fee.");
    },

    // A status change only: nothing is sent to the guardian (REQ-FIN-09, D-13).
    askGuardian() {
      return this.decide(
        "ask-guardian",
        "Waiting for the guardian's answer. Nothing is sent: contact the guardian yourself.",
      );
    },

    noteReply() {
      return this.decide("guardian-reply", "The guardian's reply is noted.");
    },

    // Sent with the line's version (If-Match, TR-API-03). When the line changed meanwhile,
    // the list is read again so the officer sees it as it is now.
    decide(route, doneText) {
      return Campus.send(this.act, async () => {
        const path = `/payments/${this.selected.id}/${route}`;
        try {
          await Campus.api("POST", path, {
            json: { note: this.note },
            ifMatch: this.selected.version,
          });
        } catch (error) {
          if (error.code === "VERSION_CHANGED") await this.afterAction();
          throw error;
        }
        await this.afterAction();
        return doneText;
      });
    },

    // After an action the line may have left the list: close it and read the list again.
    afterAction() {
      this.selected = null;
      this.candidates.items = [];
      this.plan.state = "empty";
      return this.show();
    },

    // "Show guardian contact": the application's links, then each guardian's name, mobile
    // and email, with whether the link is verified (REQ-COM-01).
    showContact() {
      this.contact.open = true;
      return Campus.fill(this.contact, async () => {
        this.contact.guardians = [];
        const query = new URLSearchParams({
          application_id: this.plan.item.application_id,
          page_size: "100",
        });
        const links = await Campus.api("GET", "/guardian-links?" + query);
        for (const link of links.items) {
          const guardian = await Campus.api("GET", `/guardians/${link.guardian_id}`);
          this.contact.guardians.push({
            full_name: guardian.full_name,
            relation: link.relation,
            verified: link.verified,
            mobile: guardian.mobile,
            email: guardian.email,
          });
        }
        return this.contact.guardians.length > 0;
      });
    },

    // The API's name similarity (0 to 1) as a whole percent, for reading only (F11).
    similarityText(candidate) {
      return `${Math.round(candidate.name_similarity * 100)}%`;
    },

    // The candidate's points as the API gives them (docs/03 §4.2).
    partsText(candidate) {
      const parts = candidate.parts;
      return `amount ${parts.amount}, reference ${parts.reference}, name ${parts.name}, date ${parts.date}`;
    },

    planAmount(name) {
      return Campus.rupees(this.plan.item[name]);
    },

    rupees(text) {
      return Campus.rupees(text);
    },

    // Alpine works out an x-text even while its element is hidden: no line open, no words.
    selectedText() {
      const line = this.selected;
      if (line === null) return "";
      return `${Campus.rupees(line.amount)} on ${line.value_date} from ${line.payer_name} (${line.bank_reference})`;
    },

    // The applicant first, then the guardians (D-01); the student number once enrolled.
    planText() {
      const plan = this.plan.item;
      return `${plan.application_no}, ${this.studentText(plan)}: ${plan.payer_names.join(", ")}`;
    },

    foundText(found) {
      const names = found.payer_names.join(", ");
      return `${found.application_no}, ${this.studentText(found)}: ${names}. Balance ${Campus.rupees(found.balance)}`;
    },

    studentText(plan) {
      return plan.student_no || "not enrolled yet"; // the API gives "" before enrolment
    },
  }));
  // "Import a bank statement" (REQ-FIN-04): the file and the balances, sent as the form is.
  // The API checks the file in the request (BAD_ROW, TOTAL_MISMATCH: nothing is imported)
  // and a job writes it (TR-API-05), which this form follows (PC5).
  Alpine.data("statementImport", () => ({
    ...Campus.form(),
    accounts: { ...Campus.part(), items: [] },
    jobId: "",
    running: false, // the job is neither done nor failed
    note: "", // why the person still waits (Campus.watchJob)

    init() {
      return Campus.fill(this.accounts, async () => {
        this.accounts.items = (await Campus.api("GET", "/bank-accounts?page_size=100")).items;
        return this.accounts.items.length > 0;
      });
    },

    submit(event) {
      return Campus.send(this, async () => {
        const form = new FormData(event.target);
        // The select holds the chosen account's index in the list (`:value` takes only the
        // website's own values, campus/web/CLAUDE.md); the API takes the account's id.
        const chosen = this.accounts.items[Number(form.get("bank_account_id"))];
        form.set("bank_account_id", chosen.id);
        this.jobId = (await Campus.api("POST", "/bank-statements", { form })).job_id;
        const job = await Campus.watchJob(this.jobId, (read, note) => this.watching(read, note));
        return this.follow(job);
      });
    },

    // "Check again": the job read once more.
    check() {
      return Campus.send(this, async () => {
        const job = await Campus.api("GET", "/jobs/" + this.jobId);
        this.watching(job, "");
        return this.follow(job);
      });
    },

    watching(job, note) {
      this.running = job.status !== "done" && job.status !== "failed";
      this.note = note;
    },

    // The import report, as the job gives it; the screen then reads its lines again.
    follow(job) {
      if (job.status === "failed") {
        throw new Campus.ApiError(0, { error: { message: "The import failed: " + job.error } });
      }
      if (job.status !== "done") return "";
      this.$dispatch("statement-imported");
      const report = job.result;
      const lines = Campus.count(report.lines, "line", "lines");
      const payments = Campus.count(report.payments, "new payment", "new payments");
      return (
        `Imported ${lines}: ${payments}, ` +
        `${report.matched} matched automatically, ${report.in_queue} in the queue, ` +
        `${report.already_known} already known.`
      );
    },
  }));
});
