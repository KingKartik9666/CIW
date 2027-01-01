// "My timetable" for a teacher (REQ-GEN-14; PRD section 4, Teacher): the published timetable,
// the teaching load of a term, and a form to report an error in that load (REQ-FAC-10).
// Every fact comes from the API through Campus.api (app.js); nothing is worked out here.
"use strict";

const DAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"];

document.addEventListener("alpine:init", () => {
  Alpine.data("teacherTimetable", () => ({
    ...Campus.part(),
    term: "2027-JAN", // lock L37, the build's term; the teacher may type another
    teacher: null, // the teacher's own row of GET /faculty/load; null without a teacher record
    reports: [], // the teacher's load error reports of the term
    version: null, // the published version; null while none is published
    meetings: [], // the teacher's meetings in it, each with its course and section names (W-22)

    init() {
      return this.show();
    },

    // The load comes first: the teacher's id is in it (GET /me does not carry it).
    show() {
      return Campus.fill(this, async () => {
        const load = await Campus.api("GET", "/faculty/load?term=" + encodeURIComponent(this.term));
        // A teacher sees only their own row. Anyone who sees several rows is not shown one.
        this.teacher = load.teachers.length === 1 ? load.teachers[0] : null;
        this.reports = load.load_error_reports;
        this.version = null;
        this.meetings = [];
        if (this.teacher !== null) {
          try {
            const path = "/timetables/published?view=teacher&id=" + this.teacher.teacher_id;
            const published = await Campus.api("GET", path);
            this.version = published.timetable;
            this.meetings = published.meetings;
          } catch (error) {
            if (error.code !== "NOT_FOUND") throw error; // NOT_FOUND: nothing is published yet
          }
        }
        return true; // the two empty messages are inside the page
      });
    },

    versionName() {
      const version = this.version;
      return `Version ${version.number} of ${version.term}, published ${Campus.shortTime(version.published_at)}`;
    },

    // Days across: Monday to Friday, and Saturday or Sunday only when a meeting falls on it.
    days() {
      const last = Math.max(4, ...this.meetings.map((meeting) => meeting.day));
      return Array.from({ length: last + 1 }, (_, day) => day);
    },

    // Periods down, from the first of the day to the last one a meeting fills.
    periods() {
      const last = Math.max(...this.meetings.map((meeting) => meeting.period + meeting.hours - 1));
      return Array.from({ length: last + 1 }, (_, period) => period);
    },

    // The meetings of one cell: a meeting of several hours fills each of its periods.
    cell(day, period) {
      return this.meetings.filter(
        (meeting) =>
          meeting.day === day && meeting.period <= period && period < meeting.period + meeting.hours,
      );
    },

    dayName(day) {
      return DAY_NAMES[day];
    },

    // "Period 2, 10:00": the time is the start of a meeting that begins in that period.
    periodName(period) {
      const starting = this.meetings.find((meeting) => meeting.period === period);
      const name = `Period ${period + 1}`;
      return starting ? `${name}, ${starting.starts_at.slice(0, 5)}` : name;
    },

    groupName(label) {
      return label === "*" ? "Whole section" : `Group ${label}`;
    },

    reportTime(report) {
      return Campus.shortTime(report.created_at);
    },
  }));

  // The "Report a load error" form, inside the screen. The template passes the screen's term;
  // after sending, an event asks the screen to load again, so the report shows in the list.
  Alpine.data("loadErrorReport", () => ({
    ...Campus.form(),
    note: "",

    // Before sending (browser run 4, D01): a blank note sends nothing and the form names it with
    // its label. Only "filled in" is checked here; the API checks the note.
    async submit(term) {
      if (this.note.trim() === "") {
        this.done = "";
        this.error = "Still to fill in: what is wrong in your load for this term.";
        return;
      }
      return Campus.send(this, async () => {
        await Campus.api("POST", "/faculty/load-errors", { json: { term, note: this.note } });
        this.note = "";
        this.$dispatch("load-error-reported");
        return "Your report was sent. Your head of department sees it with your load.";
      });
    },
  }));
});
