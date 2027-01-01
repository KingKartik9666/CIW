// "Student portal" (REQ-GEN-14; PRD section 4, Student; decision note 013 Student S1 to S6):
// the student's own fees, timetable, messages and guardian links, and from 18 what each
// guardian may see (REQ-COM-03). Every fact comes from the API through Campus.api (app.js);
// the page shows what it answers.
"use strict";

const DAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"];
const TOPIC_NAMES = {
  fees: "Fees",
  timetable: "Timetable",
  attendance: "Attendance",
  notices: "Notices",
};
const INSTALMENT_STATES = { open: "Open", paid: "Paid" };

document.addEventListener("alpine:init", () => {
  // The student's own record: the application with a student (GET /me has no student id).
  // Its student and section ids tell the fees and timetable cards what to read.
  Alpine.data("studentPortal", () => ({
    ...Campus.part(),
    record: null, // GET /applications/{application_no}

    init() {
      return Campus.fill(this, async () => {
        const own = await Campus.api("GET", "/applications?page_size=100");
        const row = own.items.find((item) => item.student_id !== null);
        if (row === undefined) return false; // not enrolled yet
        const path = "/applications/" + encodeURIComponent(row.application_no);
        this.record = await Campus.api("GET", path);
        const ids = { student_id: this.record.student_id, section_id: this.record.section_id };
        this.$dispatch("student-found", ids);
        return true;
      });
    },

    recordLine() {
      const section = this.record.offer ? `, ${this.record.offer.section_name}` : "";
      return `Student number ${this.record.student_no}${section}`;
    },
  }));

  // The student's own fees (REQ-FIN-17). 404: there is no fee plan.
  Alpine.data("studentFees", () => ({
    ...Campus.part(),
    ledger: null, // GET /students/{student_id}/ledger

    load(studentId) {
      return Campus.fill(this, async () => {
        try {
          const path = "/students/" + encodeURIComponent(studentId) + "/ledger";
          this.ledger = await Campus.api("GET", path);
          return true;
        } catch (error) {
          if (error.code === "NOT_FOUND") return false; // "There is no fee plan yet."
          throw error;
        }
      });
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
  }));

  // The published timetable of the student's own section (REQ-TT-08). 404: nothing is
  // published yet.
  Alpine.data("studentTimetable", () => ({
    ...Campus.part(),
    version: null,
    meetings: [],

    load(sectionId) {
      return Campus.fill(this, async () => {
        if (sectionId === null) return false; // no section: nothing to read
        const query = new URLSearchParams({ view: "section", id: sectionId });
        try {
          const published = await Campus.api("GET", "/timetables/published?" + query);
          this.version = published.timetable;
          this.meetings = published.meetings;
          return true;
        } catch (error) {
          if (error.code === "NOT_FOUND") return false; // "No published timetable yet"
          throw error;
        }
      });
    },

    versionName() {
      const published = Campus.shortTime(this.version.published_at);
      return `Version ${this.version.number} of ${this.version.term}, published ${published}`;
    },

    // "Tuesday 10:00, 2 hours: course, teacher, room, group" (W-22: the names come with each
    // meeting). A name the API gives as "" is left out; no ID is shown.
    meetingLine(meeting) {
      const hours = Campus.count(meeting.hours, "hour", "hours");
      const group = meeting.lab_group === "*" ? "Whole section" : `Group ${meeting.lab_group}`;
      const names = [meeting.course_name, meeting.teacher_name, meeting.room_name, group];
      const when = `${DAY_NAMES[meeting.day]} ${meeting.starts_at.slice(0, 5)}, ${hours}`;
      return `${when}: ${names.filter((name) => name !== "").join(", ")}`;
    },
  }));

  // The messages delivered to the student, newest first (013 W-21), with the notice at 18
  // that asks the student to choose again (D-36).
  Alpine.data("studentNotices", () => ({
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

  // The student's guardian links (013 Student S4): who, verified, paused, and what each may
  // see. The API says whether the student may choose (`can_consent`, from 18; D-01).
  Alpine.data("studentGuardians", () => ({
    ...Campus.part(),
    links: [], // GET /me/guardian-links

    init() {
      return Campus.fill(this, async () => {
        this.links = await Campus.api("GET", "/me/guardian-links");
        return this.links.length > 0;
      });
    },

    linkLine(link) {
      const verified = link.verified ? "Verified" : "Not yet verified";
      const paused = link.paused ? ". Paused: you decide what they see" : "";
      return `${link.guardian_full_name} (${link.relation}). ${verified}${paused}`;
    },

    // PC1 (a): the buttons show where the API's own fields allow a choice.
    mayChoose(link) {
      return link.can_consent && link.verified;
    },

    choiceNote(link) {
      if (!link.can_consent) return "You can choose from the age of 18.";
      if (!link.verified) return "The office has not verified this link yet.";
      return "";
    },
  }));

  // One button per topic, which saves the opposite of the state the API gave (REQ-COM-03).
  Alpine.data("studentChoices", () => ({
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
      return consent.granted ? "Your guardian sees this." : "Your guardian does not see this.";
    },

    buttonName(consent) {
      return consent.granted ? "Stop sharing" : "Share with my guardian";
    },
  }));

  // What the person who consents is told (the approved consent text).
  Alpine.data("studentConsentText", () => ({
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
});
