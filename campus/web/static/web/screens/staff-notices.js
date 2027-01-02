// "Staff notices" (REQ-GEN-14; PRD CI-M3 compose steps; decision note 013 W-23, Staff N1 to
// N4): the notices with a status filter, one notice with its text and deliveries, preview,
// send and the registrar's decision, and a draft of the approved timetable change notice for
// chosen sections. Every fact comes from the API through Campus.api (app.js). The API decides
// who receives a notice and checks each person's consent as the message leaves (REQ-COM-05).
"use strict";

// The one notice type staff compose (013 W-23, L-27); a test pins it to the server's value.
const COMPOSED_TYPE = "timetable_change";
const TYPE_NAMES = {
  timetable_change: "Timetable change",
  enrolment_confirmed: "Enrolment confirmed",
  consent_again: "Consent again",
};
const STATUS_NAMES = {
  draft: "Draft",
  pending_approval: "Waiting for the registrar",
  approved: "Approved",
  rejected: "Rejected",
  sending: "Sending",
  sent: "Sent",
};
// The colour word of each status the page shows (app.css data-tone; the rule in
// campus/web/CLAUDE.md): the notices' statuses and the deliveries' (REQ-COM-05); a test pins
// them to the server's, PC10. A failed email is retried and reads "Email delayed": it waits.
const TONE = {
  draft: "quiet",
  pending_approval: "wait",
  approved: "ok",
  rejected: "bad",
  sending: "info",
  sent: "ok",
  queued: "wait",
  skipped_link: "quiet",
  skipped_consent: "quiet",
  held: "wait",
  failed: "wait",
};
// Who receives a delivery (D-25, D-42) in plain words; a test pins the kinds to the server's.
const RECIPIENT_NAMES = {
  guardian: "Guardian",
  student: "Student",
  teacher: "Teacher",
};
// A delivery's status in words where the API's own words would mislead (C09): a `queued`
// delivery is not sent yet, and the API checks it again when the notice is sent (REQ-COM-05).
// Every other status shows the API's words (`shown`, REQ-COM-09).
const DELIVERY_NAMES = {
  queued: "Not sent yet (checked when sent)",
};
// A delivery's reason in words (D03): for the skip codes, the words the preview's
// `reason_labels` gives (REQ-COM-04); for the other codes the service stores (REQ-COM-07,
// REQ-COM-08), the code's own words. A test pins them to the server's. Any other reason
// text shows as the API sends it.
const REASON_NAMES = {
  skipped_link: "Not sent: the guardian link is not verified",
  skipped_consent: "Not sent: no consent for the topic",
  weekly_cap: "Weekly cap",
  amount_in_email: "Amount in email",
  no_email_address: "No email address",
};
// A notice's topic in words (B08), as on the guardian portal; a test pins the topics to the
// server's (REQ-COM-02, PC10). "" is D-36's notice at 18, which has no topic.
const TOPIC_NAMES = {
  "": "None",
  fees: "Fees",
  timetable: "Timetable",
  attendance: "Attendance",
  notices: "Notices",
};
// The fields POST /notices names in a refusal, in words (B08).
const FIELD_NAMES = {
  section_ids: "Sections",
  notice_type: "Notice type",
};

function topicWords(topic) {
  return TOPIC_NAMES[topic] ?? topic;
}

// D05: the refusal of sections with nobody to tell (K-44 R18) in one sentence that names
// them, joined the British way ("Section A and Section B"): "has" for one, "have" for more.
const NAME_LIST = new Intl.ListFormat("en-GB");
function nobodyToTell(names) {
  const sections = NAME_LIST.format(names) || "The chosen sections";
  const verb = names.length === 1 ? "has" : "have";
  return `${sections} ${verb} nobody to tell yet: no student, guardian or teacher.`;
}

document.addEventListener("alpine:init", () => {
  // The notices, oldest first as the API gives them, drafts first by default (OQ-9). The
  // person's permission keys (GET /me) decide which buttons show (PC1).
  Alpine.data("staffNotices", () => ({
    ...Campus.part(),
    status: "draft", // the filter; "" for all
    notices: [],
    next: null, // the cursor of the next page, or null
    permissions: {},
    // Whether GET /me lets this person see the notices (B07, PC1); the API checks again.
    // `known` is false until /me answers, so no sentence about the role shows before then.
    can: { known: false, see: false },

    init() {
      return this.show();
    },

    show() {
      return this.read(null);
    },

    more() {
      return this.read(this.next);
    },

    read(cursor) {
      return Campus.fill(this, async () => {
        this.permissions = (await Campus.currentUser()).permissions;
        // GET /notices serves only those who send notices (docs/02 §3): no other role reads it.
        this.can = { known: true, see: "notices.send" in this.permissions };
        if (!this.can.see) return false;
        const query = { page_size: 100 };
        if (this.status !== "") query.status = this.status;
        if (cursor !== null) query.cursor = cursor;
        const page = await Campus.api("GET", "/notices?" + new URLSearchParams(query));
        this.notices = cursor === null ? page.items : [...this.notices, ...page.items];
        this.next = page.next_cursor;
        return this.notices.length > 0;
      });
    },

    openNotice(notice) {
      this.$dispatch("notice-opened", notice.id);
    },

    typeName(notice) {
      return TYPE_NAMES[notice.notice_type] || notice.notice_type;
    },

    statusName(notice) {
      return STATUS_NAMES[notice.status] || notice.status;
    },

    // A notice's status as a colour word: the status only picks a key of the page's own table.
    tone(notice) {
      return Object.hasOwn(TONE, notice.status) ? TONE[notice.status] : "";
    },

    topicName(notice) {
      return topicWords(notice.topic);
    },

    urgentName(notice) {
      return notice.urgent ? "Urgent" : "";
    },

    createdTime(notice) {
      return Campus.shortTime(notice.created_at);
    },
  }));

  // One notice: its text, placeholders and deliveries (Staff N2, N3). Preview, Send and the
  // decision are forms inside it; after each, the notice is read again.
  Alpine.data("noticeDetail", () => ({
    ...Campus.part(),
    state: "empty", // nothing chosen yet
    noticeId: "",
    notice: null, // GET /notices/{id}

    open(noticeId) {
      this.noticeId = noticeId;
      return Campus.fill(this, async () => {
        this.notice = await Campus.api("GET", "/notices/" + encodeURIComponent(noticeId));
        return true;
      });
    },

    reload() {
      return this.open(this.noticeId);
    },

    // The opened notice as a list of one, keyed by its id: opening another notice gives
    // fresh forms, and reading the same one again keeps their messages.
    opened() {
      return this.notice === null ? [] : [this.notice];
    },

    summaryLine(notice) {
      const type = TYPE_NAMES[notice.notice_type] || notice.notice_type;
      const topic = topicWords(notice.topic);
      const status = STATUS_NAMES[notice.status] || notice.status;
      const urgent = notice.urgent ? " Urgent." : "";
      return `${type}. Topic: ${topic}. Status: ${status}.${urgent}`;
    },

    placeholderLines(notice) {
      return Object.entries(notice.placeholders || {}).map(([name, value]) => `${name}: ${value}`);
    },

    recipientName(delivery) {
      return RECIPIENT_NAMES[delivery.recipient_kind] || delivery.recipient_kind;
    },

    deliveryName(delivery) {
      return DELIVERY_NAMES[delivery.status] ?? delivery.shown;
    },

    // A delivery's status as a colour word, from the same table.
    tone(delivery) {
      return Object.hasOwn(TONE, delivery.status) ? TONE[delivery.status] : "";
    },

    // A reason that only repeats the status shows nothing: "What happened" says it (D03).
    reasonName(delivery) {
      if (delivery.reason === delivery.status) return "";
      return REASON_NAMES[delivery.reason] ?? delivery.reason;
    },

    // PC1: the registrar's buttons show for a notice the API gives an approval for, to a
    // person who holds the capability; the API checks the approver again (REQ-GEN-04).
    mayDecide(notice, permissions) {
      return notice.approval_id !== null && "notices.approve_large" in permissions;
    },
  }));

  // The sections to choose for a new draft (pg-rulings OQ-1): the timetable frame for those
  // who view timetable drafts, else the section list for those who view applications; the
  // other senders have no list of sections to read. Drafting needs notices.send (PC1): the
  // part is drawn only for a person who holds it (K-82 F20).
  Alpine.data("noticeCompose", () => ({
    ...Campus.part(),
    mayDraft: false, // true once /me shows notices.send
    sections: [],
    next: null, // the cursor of the next page of GET /sections, or null
    picked: [], // the chosen section ids, in the order chosen
    cannot: false, // true when this person cannot draft or no route gives the sections

    init() {
      return Campus.fill(this, async () => {
        const permissions = (await Campus.currentUser()).permissions;
        this.mayDraft = "notices.send" in permissions;
        if (!this.mayDraft) {
          this.cannot = true;
        } else if ("timetable_drafts.view" in permissions) {
          this.sections = (await Campus.api("GET", "/timetable-frame")).sections;
        } else if ("applications.view" in permissions) {
          await this.readSections(null);
        } else {
          this.cannot = true;
        }
        return this.sections.length > 0;
      });
    },

    more() {
      return Campus.fill(this, async () => {
        await this.readSections(this.next);
        return true;
      });
    },

    async readSections(cursor) {
      const query = cursor === null ? { page_size: 100 } : { page_size: 100, cursor };
      const page = await Campus.api("GET", "/sections?" + new URLSearchParams(query));
      this.sections = [...this.sections, ...page.items];
      this.next = page.next_cursor;
    },

    emptyNote() {
      return this.cannot ? "You cannot choose sections here." : "No section is set up yet.";
    },

    toggle(sectionId) {
      this.picked = this.picked.includes(sectionId)
        ? this.picked.filter((each) => each !== sectionId)
        : [...this.picked, sectionId];
    },

    isPicked(sectionId) {
      return this.picked.includes(sectionId);
    },

    // The chosen sections' names, in the order chosen, for the draft's refusal (D05).
    pickedNames() {
      return this.picked.map((id) => this.sections.find((section) => section.id === id).name);
    },

    // After a draft is saved, no section stays chosen for a second draft by mistake.
    clear() {
      this.picked = [];
    },
  }));

  // "Draft the notice": the approved template for the chosen sections; no free text (W-23).
  // The API decides who it reaches (K-44 R18). `names` are the chosen sections' names
  // (pickedNames), for the refusal's sentence.
  Alpine.data("noticeDraft", () => ({
    ...Campus.form(),

    async draft(sectionIds, names = []) {
      // A presence check only (B08): with no section chosen nothing is sent.
      if (sectionIds.length === 0) {
        this.done = "";
        this.error = "Still to choose: at least one section.";
        return;
      }
      return Campus.send(this, async () => {
        const body = { notice_type: COMPOSED_TYPE, section_ids: sectionIds };
        let created;
        try {
          created = await Campus.api("POST", "/notices", { json: body });
        } catch (error) {
          // Nobody to tell is 400 MALFORMED_REQUEST naming section_ids (docs/03 §5.2): the
          // page's sentence replaces the API's words, decided by the code and field (D05).
          if (
            error.code === "MALFORMED_REQUEST" &&
            error.fields.some((field) => field.name === "section_ids")
          ) {
            error.message = nobodyToTell(names);
            error.fields = [];
          }
          // Any other refusal names the API's field; the person reads it in words (B08).
          for (const field of error.fields || []) {
            field.name = FIELD_NAMES[field.name] ?? field.name;
          }
          throw error;
        }
        this.$dispatch("notice-opened", created.id);
        this.$dispatch("notice-changed");
        return "Draft saved. Preview it, then send it.";
      });
    },
  }));

  // Preview: who receives the notice now and, for the others, the API's reason (REQ-COM-04).
  Alpine.data("noticePreview", () => ({
    ...Campus.form(),
    result: null,

    preview(noticeId) {
      return Campus.send(this, async () => {
        const body = { notice_id: noticeId };
        this.result = await Campus.api("POST", "/notices/preview", { json: body });
        return "";
      });
    },

    // After a send or a decision the preview no longer describes the notice: it is cleared.
    forget() {
      this.result = null;
      this.error = "";
    },

    countsLine() {
      const guardians = this.result.guardians;
      return (
        `Recipients: ${this.result.recipients}. ` +
        `Guardians to send: ${guardians.to_send}; not sent: ${guardians.not_sent}.`
      );
    },

    // One line per reason, in the words the API gives for it.
    reasonLines() {
      const guardians = this.result.guardians;
      return Object.keys(guardians.reasons).map(
        (code) => `${guardians.reason_labels[code] || code}: ${guardians.reasons[code]}`,
      );
    },
  }));

  // Send: the API starts the sending job, or asks the registrar first (REQ-COM-10). Either
  // way the notice has a new status, so it is read again at once (D04). The job's progress
  // is read every 2 seconds, and "Check again" reads it once more (PC5); when the watch
  // ends, the notice is read again.
  Alpine.data("noticeSend", () => ({
    ...Campus.form(),
    jobId: null,
    job: null,
    note: "",
    watching: null, // the watch of the job, while there is one

    send(noticeId) {
      return Campus.send(this, async () => {
        const path = "/notices/" + encodeURIComponent(noticeId) + "/send";
        const answer = await Campus.api("POST", path);
        this.$dispatch("notice-changed");
        if (answer.job_id === null) return "Sent to the registrar for approval.";
        this.jobId = answer.job_id;
        this.watching = this.watch();
        return "Sending has started.";
      });
    },

    async watch() {
      try {
        await Campus.watchJob(this.jobId, (job, note) => {
          this.job = job;
          this.note = note;
        });
      } catch (error) {
        this.error = Campus.describe(error);
      }
      this.$dispatch("notice-changed");
    },

    async checkAgain() {
      try {
        this.job = await Campus.api("GET", "/jobs/" + encodeURIComponent(this.jobId));
        this.note = "";
      } catch (error) {
        this.error = Campus.describe(error);
      }
    },

    jobLine() {
      return this.job === null ? "" : `Sending: ${this.job.status}.`;
    },
  }));

  // The registrar approves or rejects a notice that waits (REQ-COM-10, D-07; OQ-5).
  Alpine.data("noticeDecision", () => ({
    ...Campus.form(),
    note: "",

    decide(approvalId, decision) {
      return Campus.send(this, async () => {
        const path = "/approvals/" + encodeURIComponent(approvalId) + "/decision";
        await Campus.api("POST", path, { json: { decision, note: this.note } });
        this.$dispatch("notice-changed");
        return "Decision saved.";
      });
    },
  }));
});
