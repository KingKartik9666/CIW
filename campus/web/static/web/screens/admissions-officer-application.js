// "Application and document check" (REQ-GEN-14; PRD screen CI-S2, with the registrar's
// decision of PRD section 10.2). The application comes from the address, ?no=<application
// number> (PC4): the board and the overview link here, so the home menu has no row for it.
// The officer checks each document (REQ-ADM-05 to REQ-ADM-07) and recommends (REQ-ADM-12);
// the registrar decides (REQ-ADM-14, D-09). Each control shows when /me holds the capability
// its route needs (PC1); the API decides every status, rule and refusal.
"use strict";

// PRD CI-S2 words.
const NO_DOCUMENTS = "Accounts cannot open documents.";
const READER_DOWN = "Automatic reading is not available. Please type the fields.";

// The Guardian part (REQ-COM-01, D-24, D-40).
const GUARDIAN_LINKED =
  "The guardian's account is created and linked. Verify the guardian's email next.";
const HAS_ACCOUNT =
  "This guardian already has an account; the system administrator can give its id.";
const EMAIL_TAKEN = "This email is already used."; // the API's words (a test pins them)

// The colour word of each status the page shows (app.css, data-tone; campus/web/CLAUDE.md):
// every ApplicationStatus and DocumentStatus value (campus/admissions/domain.py), each to one of
// the five tone words. The API's status only picks a key; the word is the page's own.
const TONE = {
  draft: "info",
  submitted: "wait",
  in_review: "wait",
  eligible: "ok",
  not_eligible: "bad",
  offered: "wait",
  accepted: "ok",
  enrolled: "ok",
  withdrawn: "quiet",
  expired: "quiet",
  rejected: "bad",
  missing: "wait",
  uploaded: "wait",
  verified: "ok",
  returned: "bad",
};

document.addEventListener("alpine:init", () => {
  Alpine.data("admissionsOfficerApplication", () => ({
    ...Campus.part(),
    no: "", // the application number in the address
    permissions: {}, // GET /me: {capability: [scopes]}
    application: null, // GET /applications/{no}
    forbidden: false, // the API refused with 403: the PRD's permission words are shown too

    init() {
      this.no = Campus.query("no");
      return this.load();
    },

    // Read the application; again after each action on this page ("application-changed").
    load() {
      return Campus.fill(this, async () => {
        if (this.no === "") return false; // nothing to show: choose one on the board
        this.forbidden = false;
        this.permissions = (await Campus.currentUser()).permissions;
        try {
          this.application = await Campus.api("GET", "/applications/" + encodeURIComponent(this.no));
        } catch (error) {
          this.forbidden = error.status === 403;
          throw error;
        }
        return true;
      });
    },

    can(capability) {
      return capability in this.permissions;
    },

    // An API word such as "not_eligible" or "class_12_marksheet", as words.
    words(text) {
      return text.replaceAll("_", " ");
    },

    // An API word shown on its own, as words with a capital (browser run 3 C04):
    // "not_eligible" as "Not eligible"; an empty or missing value as "".
    label(text) {
      if (!text) return "";
      const words = this.words(text);
      return words.charAt(0).toUpperCase() + words.slice(1);
    },

    // The colour word of an application's or a document's status; "" for a status the table
    // does not hold (an inherited key such as "constructor" too).
    tone(item) {
      return Object.hasOwn(TONE, item.status) ? TONE[item.status] : "";
    },

    time(text) {
      return Campus.shortTime(text);
    },

    // No checklist document has a file yet (a missing kind has no id).
    nothingUploaded() {
      return this.application.documents.every((document) => document.id === null);
    },

    // PRD CI-S2 empty state "Last reminder 8 Dec", as a date (pg-rulings OQ8).
    reminderLine() {
      const date = Campus.shortTime(this.application.last_reminder_at).slice(0, 10);
      return date ? `Last reminder ${date}` : "";
    },

    notVerifiedLine() {
      const kinds = this.application.missing_documents.map((kind) => this.words(kind));
      return kinds.length ? `Not yet verified: ${kinds.join(", ")}` : "";
    },

    // REQ-ADM-18: the API names the documents whose name differs; a person checks them.
    namesLine() {
      const kinds = this.application.names_to_check.map((kind) => this.words(kind));
      return kinds.length ? `Check the name on: ${kinds.join(", ")}` : "";
    },

    // The offer part (R23): present whenever an offer exists, even after it expired.
    offerLine() {
      const offer = this.application.offer;
      if (!offer) return "";
      const reply = Campus.shortTime(offer.reply_by);
      const held = Campus.shortTime(offer.seat_hold_expires_at);
      return `Offer: ${offer.section_name}. Reply by ${reply}. Seat held until ${held}.`;
    },

    // Staff read the offer's fee plan on the finance screens (R55): it is null here.
    planElsewhere() {
      const offer = this.application.offer;
      return Boolean(offer) && offer.fee_plan === null;
    },

    // The reasons the applicant also sees (REQ-ADM-10, D-09), each when the API gives one.
    reasonLines() {
      const application = this.application;
      const lines = [];
      if (application.rejection_reason) lines.push(`Reason for rejection: ${application.rejection_reason}`);
      if (application.query_note) lines.push(`Registrar's query: ${application.query_note}`);
      if (application.not_eligible_reason) lines.push(`Not eligible: ${application.not_eligible_reason}`);
      return lines;
    },
  }));

  // One uploaded document: open its file, ask the reader for a suggestion, verify or return.
  // The page passes the document each time, so a call carries the version just read.
  Alpine.data("documentCheck", () => ({
    ...Campus.form(),
    // What the officer types or corrects (PRD CI-S2 fields; "result" is the Class 12
    // percentage, pg-rulings OQ4). Only the fields with a value are sent.
    nameOnDocument: "",
    result: "",
    lastFour: "",
    issueDate: "",
    reason: "",
    suggestionId: "", // the reader's suggestion the officer accepts with Verify (REQ-GEN-12)
    reading: false,
    readerNote: "",
    readerError: "",
    jobId: "", // the reader's job while it is not finished ("Check again", PC5)
    fileUrl: "",
    fileUntil: "",
    fileError: "",

    // TR-SEC-06: a link that works for a few minutes; the browser downloads the file.
    async openFile(doc) {
      this.fileUrl = "";
      this.fileUntil = "";
      this.fileError = "";
      try {
        const path = `/application-documents/${encodeURIComponent(doc.id)}/file`;
        const link = await Campus.api("GET", path);
        this.fileUrl = Campus.fileLink(link.url);
        this.fileUntil = Campus.shortTime(link.expires_at);
      } catch (error) {
        const words = Campus.describe(error);
        this.fileError = error.status === 403 ? `${NO_DOCUMENTS} ${words}` : words;
      }
    },

    // REQ-ADM-07, D-04: the reader runs as a job; Campus.watchJob reads it until it ends.
    // The fields stay open for typing while it runs (PRD CI-S2 loading).
    async read(doc) {
      this.reading = true;
      this.readerNote = "";
      this.readerError = "";
      try {
        const json = { document_id: doc.id };
        this.jobId = (await Campus.api("POST", "/ai/read-document", { json })).job_id;
        const job = await Campus.watchJob(this.jobId, (_job, note) => {
          this.readerNote = note;
        });
        this.useJob(job);
      } catch (error) {
        this.readerError = `${READER_DOWN} ${Campus.describe(error)}`;
      } finally {
        this.reading = false;
      }
    },

    // The watch stopped before the job ended: "Check again" reads it once more.
    waitingForJob() {
      return this.jobId !== "" && !this.reading;
    },

    async checkAgain() {
      try {
        this.useJob(await Campus.api("GET", "/jobs/" + encodeURIComponent(this.jobId)));
      } catch (error) {
        this.readerError = `${READER_DOWN} ${Campus.describe(error)}`;
      }
    },

    // A finished job: its suggestion fills the fields for the officer to compare and correct
    // (a field the document does not show stays as typed), or the PRD words ask for typing.
    useJob(job) {
      if (job.status !== "done" && job.status !== "failed") return; // "Check again" later
      this.jobId = "";
      if (job.status === "failed") {
        this.readerError = READER_DOWN;
        return;
      }
      const result = job.result;
      if (result.outcome !== "read") {
        this.readerError = `${READER_DOWN} Reason: ${result.reason.replaceAll("_", " ")}.`;
        return;
      }
      this.suggestionId = result.suggestion_id;
      this.nameOnDocument = result.fields.name_on_document ?? this.nameOnDocument;
      this.result = result.fields.class_12_percent ?? this.result;
      this.lastFour = result.fields.identity_last_four ?? this.lastFour;
      this.readerNote =
        "The reader's suggestion is in the fields. Compare them with the document and correct them.";
    },

    verify(doc) {
      const json = { decision: "verify" };
      if (this.suggestionId) json.suggestion_id = this.suggestionId;
      if (this.nameOnDocument) json.name_on_document = this.nameOnDocument;
      if (this.result) json.class_12_percent = this.result;
      if (this.lastFour) json.identity_last_four = this.lastFour;
      if (this.issueDate) json.issue_date = this.issueDate;
      return this.decide(doc, json, "Verified.");
    },

    // "Return with reason": the API wants the reason and nothing else (REQ-ADM-06).
    sendBack(doc) {
      const json = { decision: "return", reason: this.reason };
      return this.decide(doc, json, "Returned. The applicant sees the reason and can upload again.");
    },

    decide(doc, json, doneText) {
      return Campus.send(this, async () => {
        const path = `/application-documents/${encodeURIComponent(doc.id)}/decision`;
        await Campus.api("POST", path, { json, ifMatch: doc.version });
        this.nameOnDocument = "";
        this.result = "";
        this.lastFour = "";
        this.issueDate = "";
        this.reason = "";
        this.suggestionId = "";
        this.$dispatch("application-changed");
        return doneText;
      });
    },
  }));

  // An action on the whole application: POST /applications/{no}/<action> with the version
  // the page read (If-Match, TR-API-03); afterwards the page reads the application again.
  Alpine.data("applicationAction", () => ({
    ...Campus.form(),
    text: "", // a reason or a note, for the actions that take one

    post(application, action, json, doneText) {
      return Campus.send(this, async () => {
        const path = `/applications/${encodeURIComponent(application.application_no)}/${action}`;
        await Campus.api("POST", path, { json, ifMatch: application.version });
        this.text = "";
        this.$dispatch("application-changed");
        return doneText;
      });
    },

    // REQ-ADM-12: the API refuses with DOCUMENT_MISSING until every document is verified.
    recommend(application) {
      return this.post(
        application,
        "recommend",
        undefined,
        "Recommended. The registrar can now decide.",
      );
    },

    // REQ-ADM-04 (pg-rulings OQ10): the officer submits the applicant's draft.
    submit(application) {
      const done = "Submitted. The documents can now be checked.";
      return this.post(application, "submit", undefined, done);
    },

    // REQ-ADM-10, D-30: evaluate the rules again, or confirm not eligible with a reason.
    evaluate(application) {
      const json = { decision: "evaluate" };
      return this.post(application, "eligibility", json, "Eligibility evaluated again.");
    },

    confirmNotEligible(application) {
      const json = { decision: "confirm_not_eligible", reason: this.text };
      const done = "Confirmed not eligible. The applicant sees the reason.";
      return this.post(application, "eligibility", json, done);
    },

    // REQ-ADM-11.
    withdraw(application) {
      return this.post(application, "withdraw", undefined, "Withdrawn.");
    },

    // The registrar (D-09): the waiting list only after a NO_SEAT refusal (the API checks),
    // a rejection with the reason the applicant sees, or a query back to review.
    waitlist(application) {
      return this.post(application, "waitlist", undefined, "Put on the waiting list.");
    },

    reject(application) {
      const json = { reason: this.text };
      return this.post(application, "reject", json, "Rejected. The applicant sees the reason.");
    },

    query(application) {
      const json = { note: this.text };
      return this.post(application, "query", json, "Sent back to review with your note.");
    },
  }));

  // The offer form's choices: the intake's sections with their free seats (REQ-ADM-13) and
  // the approved fee structures of the programme and intake (W-07).
  Alpine.data("offerChoices", () => ({
    ...Campus.part(),
    sections: [],
    structures: [],

    load(application) {
      return Campus.fill(this, async () => {
        const sections = new URLSearchParams({
          intake_id: application.intake_id,
          page_size: "100",
        });
        this.sections = (await Campus.api("GET", "/sections?" + sections)).items;
        const structures = new URLSearchParams({
          programme_id: application.programme_id,
          intake_id: application.intake_id,
          page_size: "100",
        });
        this.structures = (await Campus.api("GET", "/fee-structures?" + structures)).items;
        return true;
      });
    },
  }));

  // Approve offer (REQ-ADM-14, TR-CON-01): the API holds the seat, makes the fee plan and
  // refuses with NO_SEAT when no seat is free. One Idempotency-Key per offer (TR-API-04): a
  // retry after a lost answer sends the same key, so the API gives back the first offer.
  Alpine.data("offerForm", () => ({
    ...Campus.form(),
    section: null, // the chosen section
    structure: null, // the chosen fee structure
    scholarship: "", // "" is no scholarship
    replyBy: "", // typed in a datetime-local input; no date is proposed (PC3)
    key: "",
    made: null, // the offer the API made: its fee plan is shown here only (R55)

    chooseSection(section) {
      this.section = section;
    },

    chooseStructure(structure) {
      this.structure = structure;
      this.scholarship = "";
    },

    chooseScholarship(code) {
      this.scholarship = code;
    },

    // A fee structure has one scholarship rule or none (D-22).
    scholarships() {
      return this.structure && this.structure.scholarship_code ? [this.structure.scholarship_code] : [];
    },

    isScholarship(code) {
      return this.scholarship === code;
    },

    // A scholarship code as words, with the chosen structure's percent when it gives one
    // (browser run 2 B15): "merit" as "Merit scholarship (10%)". The form sends the code.
    scholarshipLabel(code) {
      const words = code.replaceAll("_", " ");
      const name = `${words.charAt(0).toUpperCase()}${words.slice(1)} scholarship`;
      const percent = this.structure.scholarship_percent;
      return percent ? `${name} (${percent}%)` : name;
    },

    sectionLabel(section) {
      return `${section.name}: ${Campus.count(section.free_seats, "free seat", "free seats")}`;
    },

    structureLabel(structure) {
      return `${structure.name}: ${Campus.rupees(structure.total)}`;
    },

    async submit(application) {
      // A presence check only (browser run F12): the API checks everything else.
      const missing = [];
      if (!this.section) missing.push("a section");
      if (!this.structure) missing.push("a fee structure");
      if (this.replyBy === "") missing.push("a reply-by date");
      if (missing.length > 0) {
        this.done = "";
        this.error = `Still to choose: ${missing.join(", ")}.`;
        return;
      }
      return Campus.send(this, async () => {
        this.made = null;
        this.key = this.key || Campus.newKey();
        const json = {
          section_id: this.section ? this.section.id : null,
          reply_by: Campus.withOffset(this.replyBy),
          fee_structure_id: this.structure ? this.structure.id : null,
          scholarship_code: this.scholarship,
        };
        const path = `/applications/${encodeURIComponent(application.application_no)}/offer`;
        const options = { json, idempotencyKey: this.key, ifMatch: application.version };
        this.made = await Campus.api("POST", path, options);
        this.key = ""; // the next offer is a new action
        this.$dispatch("application-changed");
        const reply = Campus.shortTime(this.made.reply_by);
        return `Offer approved for ${this.made.section_name}. Reply by ${reply}.`;
      });
    },

    planLines() {
      const plan = this.made && this.made.fee_plan;
      if (!plan) return [];
      return [
        `Total ${Campus.rupees(plan.total)}`,
        `Scholarship ${Campus.rupees(plan.scholarship)}`,
        `Payable ${Campus.rupees(plan.payable)}`,
        ...plan.instalments.map((line) => `Due ${line.due}: ${Campus.rupees(line.amount)}`),
      ];
    },
  }));

  // The Guardian part: the application's guardian links (REQ-COM-01). With no link, the
  // admissions officer creates the guardian's account and links it (D-24, D-40); staff verify
  // the guardian's current email on each unverified link (D-14). The API decides each step.
  Alpine.data("guardianLinks", () => ({
    ...Campus.part(),
    applicationId: "", // the id only: an "application" here would hide the page's from x-init
    items: [],
    next_cursor: null,
    mayCreate: false, // D-40: the officer adds guardian accounts by role (no capability in /me)
    mayVerify: false, // "guardian_contacts" in /me (PC1)
    // The form: name and email start as the application's; the password is the officer's.
    account: { ...Campus.form(), full_name: "", email: "", password: "", userId: "" },
    change: Campus.form(), // the Verify buttons' result line

    load(application) {
      this.applicationId = application.id;
      this.account.full_name = application.guardian_name;
      this.account.email = application.guardian_email;
      return this.read();
    },

    read() {
      return Campus.fill(this, async () => {
        const me = await Campus.currentUser();
        this.mayCreate = me.roles.includes("admissions_officer");
        this.mayVerify = "guardian_contacts" in me.permissions;
        const query = new URLSearchParams({
          application_id: this.applicationId,
          page_size: "100",
        });
        const page = await Campus.api("GET", "/guardian-links?" + query);
        this.items = page.items;
        this.next_cursor = page.next_cursor;
        return page.items.length > 0;
      });
    },

    // "Show more": the next page, added below (PC9).
    more() {
      return Campus.fill(this, async () => {
        const query = new URLSearchParams({
          application_id: this.applicationId,
          page_size: "100",
          cursor: this.next_cursor,
        });
        const page = await Campus.api("GET", "/guardian-links?" + query);
        this.items.push(...page.items);
        this.next_cursor = page.next_cursor;
        return true;
      });
    },

    // D-14: the address the guardian verified, while it is still their current one.
    emailText(link) {
      return link.verified ? link.verified_email : "not verified yet";
    },

    pausedText(link) {
      return link.paused ? "yes" : "no";
    },

    canVerify(link) {
      return this.mayVerify && !link.verified;
    },

    showCreate() {
      return this.state === "empty" && this.mayCreate;
    },

    // POST /admin/users with the guardian role, then POST /guardian-links with the new
    // account's id. The password is sent once and not kept. If the link is refused, the
    // account stays made: sending again sends only the link, for the same account.
    async createAndLink() {
      const form = this.account;
      // Browser run 4, D01: a presence check only, as on the board; the API checks the rest,
      // the password's rules too (PC1). Not when the account is made and only the link is left.
      if (form.userId === "") {
        const missing = [
          [form.full_name, "guardian's name"],
          [form.email, "guardian's email"],
          [form.password, "initial password"],
        ]
          .filter(([value]) => value === "")
          .map(([, words]) => words);
        if (missing.length > 0) {
          form.done = "";
          form.error = `Still to fill in: ${missing.join(", ")}.`;
          return;
        }
      }
      const json = {
        email: form.email,
        full_name: form.full_name,
        roles: ["guardian"],
        password: form.password,
      };
      form.password = "";
      return Campus.send(form, async () => {
        form.userId = form.userId || (await this.createAccount(json));
        const link = { application_id: this.applicationId, guardian_user_id: form.userId };
        await Campus.api("POST", "/guardian-links", { json: link });
        form.userId = "";
        await this.read();
        return GUARDIAN_LINKED;
      });
    },

    // A taken email means the guardian already has an account. The officer cannot list
    // accounts (GET /admin/users is the system administrator's), so the words say who can help.
    async createAccount(json) {
      try {
        return (await Campus.api("POST", "/admin/users", { json })).id;
      } catch (error) {
        const fields = error.fields ?? [];
        if (fields.some((field) => field.name === "email" && field.problem === EMAIL_TAKEN)) {
          error.message = `${HAS_ACCOUNT} ${error.message}`;
        }
        throw error;
      }
    },

    // With the version the list read (TR-API-03). The list is read again afterwards, after a
    // refusal too, so it shows what the API now holds.
    verify(link) {
      this.account.done = ""; // "Verify ... next" is done or answered now
      return Campus.send(this.change, async () => {
        try {
          const path = `/guardian-links/${encodeURIComponent(link.id)}/verify`;
          await Campus.api("POST", path, { ifMatch: link.version });
        } finally {
          await this.read();
        }
        return "The guardian's email is verified.";
      });
    },
  }));
});
