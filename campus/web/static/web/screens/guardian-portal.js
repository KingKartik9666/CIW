// "Guardian portal" (REQ-GEN-14; PRD screen CI-S6): the guardian's linked children, each
// child's cards (fees, timetable), the messages sent to the guardian, and "Change what I
// receive". Every fact comes from the API through Campus.api (app.js). The API decides who
// is linked and which topics show (REQ-COM-11); the page shows what it answers.
"use strict";

const DAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"];
const TOPIC_NAMES = {
  fees: "Fees",
  timetable: "Timetable",
  attendance: "Attendance",
  notices: "Notices",
};
const INSTALMENT_STATES = { open: "Open", paid: "Paid" };

// A topic's state as the API gives it ({topic, granted}), or undefined.
function topicState(page, topic) {
  return page.consents.find((each) => each.topic === topic);
}

document.addEventListener("alpine:init", () => {
  // The children linked to the guardian; their names show first (CI-S6 loading). Choosing a
  // child tells the cards which page to read.
  Alpine.data("guardianPortal", () => ({
    ...Campus.part(),
    children: [], // GET /guardian/students
    chosen: null, // the child whose cards show

    init() {
      return Campus.fill(this, async () => {
        this.children = await Campus.api("GET", "/guardian/students");
        if (this.children.length === 0) return false; // "No student is linked ..."
        this.choose(this.children[0]);
        return true;
      });
    },

    choose(child) {
      this.chosen = child;
      this.$dispatch("child-chosen", child.student_id);
    },

    // The child filter shows only when more than one child is linked (CI-S6 filters).
    several() {
      return this.children.length > 1;
    },
  }));

  // The chosen child's cards: one call gives the link, the topics and the fees and timetable
  // parts the guardian may see now.
  Alpine.data("guardianChild", () => ({
    ...Campus.part(),
    studentId: "",
    page: null, // GET /guardian/students/{student_id}

    // Another child empties the page while it loads, so the choices under it start afresh;
    // reading the same child again keeps them, with their words.
    load(studentId) {
      if (studentId !== this.studentId) this.page = null;
      this.studentId = studentId;
      return Campus.fill(this, async () => {
        this.page = await Campus.api("GET", "/guardian/students/" + encodeURIComponent(studentId));
        return true;
      });
    },

    // After a choice is saved, the API's new state is read again.
    reload() {
      return this.load(this.studentId);
    },

    // OQ-4: the API's `paused` flag of this read (REQ-COM-03, D-01).
    pausedNote() {
      return this.page.paused ? "This child is 18 or older. They decide what you can see." : "";
    },

    // A null part has no reason in the answer: the topic's own state tells which sentence.
    feesNote() {
      return topicState(this.page, "fees").granted
        ? "There is no fee plan yet."
        : "You have not chosen to receive fee information.";
    },

    timetableNote() {
      return topicState(this.page, "timetable").granted
        ? "No timetable is published yet."
        : "You have not chosen to receive the timetable.";
    },

    money(amount) {
      return Campus.rupees(amount);
    },

    instalmentLine(instalment) {
      const state = INSTALMENT_STATES[instalment.status] || instalment.status;
      const amount = Campus.rupees(instalment.amount);
      const due = Campus.rupees(instalment.amount_due);
      const line = `Instalment ${instalment.number}, due ${instalment.due_date}: ${amount}.`;
      return `${line} Still to pay: ${due}. ${state}`;
    },

    paymentLine(payment) {
      const line = `${Campus.rupees(payment.amount)} received on ${payment.value_date}.`;
      const receipts = payment.receipt_numbers.join(", ");
      return receipts ? `${line} Receipt ${receipts}` : line;
    },

    receiptLine(receipt) {
      const issued = Campus.shortTime(receipt.issued_at);
      return `Receipt ${receipt.number}: ${Campus.rupees(receipt.amount)}, issued ${issued}`;
    },

    versionName(timetable) {
      return `Version ${timetable.number} of ${timetable.term}`;
    },

    // "Tuesday 10:00, 2 hours: course, teacher, room, group". A name the API gives as ""
    // is left out; no ID is shown.
    meetingLine(meeting) {
      const hours = Campus.count(meeting.hours, "hour", "hours");
      const group = meeting.group_label === "*" ? "Whole section" : `Group ${meeting.group_label}`;
      const names = [meeting.course_name, meeting.teacher_name, meeting.room_name, group];
      const when = `${DAY_NAMES[meeting.day]} ${meeting.starts_at.slice(0, 5)}, ${hours}`;
      return `${when}: ${names.filter((name) => name !== "").join(", ")}`;
    },
  }));

  // "Change what I receive": one button per topic, which saves the opposite of the state the
  // API gave (REQ-COM-02). The API checks the link and the age (REQ-COM-01, REQ-COM-03).
  Alpine.data("guardianChoices", () => ({
    ...Campus.form(),

    toggle(linkId, consent) {
      return Campus.send(this, async () => {
        const choice = { link_id: linkId, topic: consent.topic, granted: !consent.granted };
        await Campus.api("POST", "/consents", { json: choice });
        this.$dispatch("consent-saved");
        return "Your choice is saved. You can change it at any time.";
      });
    },

    topicName(topic) {
      return TOPIC_NAMES[topic] || topic;
    },

    stateName(consent) {
      return consent.granted ? "You receive this." : "You do not receive this.";
    },

    buttonName(consent) {
      return consent.granted ? "Stop receiving" : "Start receiving";
    },
  }));

  // What the person who consents is told (the approved consent text).
  Alpine.data("guardianConsentText", () => ({
    ...Campus.part(),
    text: "",

    init() {
      return Campus.fill(this, async () => {
        try {
          this.text = (await Campus.api("GET", "/consents/notice")).text;
          return true;
        } catch (error) {
          if (error.code === "NOT_FOUND") return false; // no text is approved yet
          throw error;
        }
      });
    },
  }));

  // The messages delivered to the guardian, newest first (013 W-21). One list for the
  // account: a message names no child.
  Alpine.data("guardianNotices", () => ({
    ...Campus.part(),
    items: [],
    next: null, // the cursor of the next page, or null

    init() {
      return this.read(null);
    },

    more() {
      return this.read(this.next);
    },

    read(cursor) {
      return Campus.fill(this, async () => {
        const query = cursor === null ? { page_size: 100 } : { page_size: 100, cursor };
        const page = await Campus.api("GET", "/me/notices?" + new URLSearchParams(query));
        this.items = cursor === null ? page.items : [...this.items, ...page.items];
        this.next = page.next_cursor;
        return this.items.length > 0;
      });
    },

    sentTime(item) {
      return Campus.shortTime(item.delivered_at);
    },
  }));
});
