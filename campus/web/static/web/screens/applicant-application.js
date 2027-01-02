// "My application" for an applicant (REQ-GEN-14; PRD screen CI-S10 as L-10 limits it; decision
// note 012). The admissions officer creates and submits the application; here the applicant
// reads what to do next (REQ-ADM-20), their documents, offer and fee plan (W-06), and uploads
// a document. Every fact comes from the API; the page decides nothing (PC1).
"use strict";

const MONTHS = [
  "January",
  "February",
  "March",
  "April",
  "May",
  "June",
  "July",
  "August",
  "September",
  "October",
  "November",
  "December",
];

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

// An API date, or the date of an API time, in the long form of the API's own next_action line
// (browser run 2 B14, run 3 C03): "2026-12-12" as "12 December 2026", as given (TR-API-09).
function longDate(text) {
  if (!text) return "";
  const [year, month, day] = text.slice(0, 10).split("-");
  return `${day} ${MONTHS[Number(month) - 1]} ${year}`;
}

// An API time in the same long form: Campus.shortTime's "2026-12-12 18:00" as
// "12 December 2026, 18:00".
function longTime(text) {
  const short = Campus.shortTime(text);
  if (short === "") return "";
  return `${longDate(short)}, ${short.slice(11)}`;
}

document.addEventListener("alpine:init", () => {
  Alpine.data("applicantApplication", () => ({
    ...Campus.part(),
    permissions: {}, // GET /me: {capability: [scopes]}
    application: null, // GET /applications/{no} of the applicant's own application

    init() {
      return this.load();
    },

    // The list holds only the applicant's own applications (scope own); the page shows the
    // first (pg-rulings OQ7). Read again after an upload ("application-changed").
    load() {
      return Campus.fill(this, async () => {
        this.permissions = (await Campus.currentUser()).permissions;
        const page = await Campus.api("GET", "/applications?page_size=100");
        if (page.items.length === 0) return false;
        const no = page.items[0].application_no;
        this.application = await Campus.api("GET", "/applications/" + encodeURIComponent(no));
        return true;
      });
    },

    can(capability) {
      return capability in this.permissions;
    },

    // A code of the API in words with a capital (browser run 3 C03, C04): "class_12_marksheet"
    // reads "Class 12 marksheet".
    words(text) {
      const plain = text.replaceAll("_", " ");
      return plain.charAt(0).toUpperCase() + plain.slice(1);
    },

    // The colour word of an application's or a document's status; "" for a status the table
    // does not hold (an inherited key such as "constructor" too).
    tone(item) {
      return Object.hasOwn(TONE, item.status) ? TONE[item.status] : "";
    },

    // A document's upload time in the offer line's long form (browser run 3 C03).
    time(text) {
      return longTime(text);
    },

    // W-04: the date of the officer's last reminder; the officer's note is never sent here.
    reminderLine() {
      const date = longDate(this.application.last_reminder_at);
      return date ? `The admissions office reminded you on ${date}.` : "";
    },

    returnLine(doc) {
      return doc.return_reason ? `Returned: ${doc.return_reason}` : "";
    },

    // Words only: the button is on every row and the API decides (PRD 10.2, a returned
    // document shows its reason and an upload button).
    uploadWords(doc) {
      return doc.status === "returned" ? "Upload again" : "Upload";
    },

    // The offer part (R23), present whenever an offer exists.
    offerLine() {
      const offer = this.application.offer;
      if (!offer) return "";
      const reply = longTime(offer.reply_by);
      const held = longTime(offer.seat_hold_expires_at);
      return `Your offer: ${offer.section_name}. Please reply by ${reply}. Your seat is held until ${held}.`;
    },

    // W-06, D-45: the API gives the plan while it applies, and null otherwise.
    planLines() {
      const plan = this.application.offer && this.application.offer.fee_plan;
      if (!plan) return [];
      return [
        `Total ${Campus.rupees(plan.total)}`,
        `Scholarship ${Campus.rupees(plan.scholarship)}`,
        `Payable ${Campus.rupees(plan.payable)}`,
        ...plan.instalments.map((line) => `Due ${longDate(line.due)}: ${Campus.rupees(line.amount)}`),
      ];
    },

    // The reasons the applicant sees: a rejection (REQ-ADM-11) and a confirmed not eligible
    // result (REQ-ADM-10).
    reasonLines() {
      const lines = [];
      if (this.application.rejection_reason) {
        lines.push(`Why your application was rejected: ${this.application.rejection_reason}`);
      }
      if (this.application.not_eligible_reason) {
        lines.push(`Why you are not eligible: ${this.application.not_eligible_reason}`);
      }
      return lines;
    },

    enrolledLine() {
      const number = this.application.student_no;
      return number ? `You are enrolled. Your student number is ${number}.` : "";
    },
  }));

  // One document of the checklist: open its file (TR-SEC-06) or upload it (REQ-ADM-05). The
  // API checks the kind, type, size and status, and answers with its words.
  Alpine.data("documentRow", () => ({
    ...Campus.form(),
    fileUrl: "",
    fileUntil: "",
    fileError: "",

    async openFile(doc) {
      this.fileUrl = "";
      this.fileUntil = "";
      this.fileError = "";
      try {
        const path = `/application-documents/${encodeURIComponent(doc.id)}/file`;
        const link = await Campus.api("GET", path);
        this.fileUrl = Campus.fileLink(link.url);
        this.fileUntil = longTime(link.expires_at);
      } catch (error) {
        this.fileError = Campus.describe(error);
      }
    },

    // The form holds the chosen file; the row's kind is added here as the API gave it (an API
    // value is never bound to an input). Both are sent as a multipart body.
    upload(event, application, doc) {
      return Campus.send(this, async () => {
        const path = `/applications/${encodeURIComponent(application.application_no)}/documents`;
        const form = new FormData(event.target);
        form.set("kind", doc.kind);
        await Campus.api("POST", path, { form });
        this.$dispatch("application-changed");
        return "Uploaded. The admissions office will check it.";
      });
    },
  }));
});
