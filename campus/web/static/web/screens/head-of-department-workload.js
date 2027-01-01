// "Workload board" for a head of department (REQ-GEN-14; PRD screen CI-S5): the load bars of a
// term, the teachers' error reports, the courses without a teacher with the proposed teachers,
// assigning, a load exception and the qualifications waiting for approval (REQ-FAC-01 to
// REQ-FAC-10). The API decides who sees which teacher and checks every limit and
// qualification; the page shows its answers in its order (REQ-FAC-09: no ranking).
"use strict";

document.addEventListener("alpine:init", () => {
  Alpine.data("headOfDepartmentWorkload", () => ({
    ...Campus.part(),
    term: "2027-JAN", // lock L37, the build's term; the head may type or pick another
    terms: [], // the terms GET /faculty/terms names, for the term box (OQ4 C)
    canEdit: false, // /me.permissions has teaching_load.edit: the head's controls (PC1)
    load: null, // GET /faculty/load: {term, weekly_limit, teachers, load_error_reports}
    openPart: Campus.part(), // the courses without a teacher
    proposals: null, // GET /faculty/proposals: {proposal, alternatives}
    groups: "", // laboratory group labels typed for Propose, for example "B1,B2" (OQ10 A)
    sectionId: "", // the section chosen for Propose; "" for every section
    sections: [], // [{id, name}] of the open courses, for the section choice
    courses: [], // [{id, name}] of the open courses, for the course filter
    courseId: "", // the chosen course: filters the open courses, marks qualified teachers
    qualifiedPart: { state: "", error: "" }, // no course is chosen yet: nothing to show
    qualified: null, // teacher ids approved for the chosen course; null when none is chosen
    qualifiedOnly: false,
    action: Campus.form(), // Assign
    exceptionForm: Campus.form(), // Request exception (REQ-FAC-03)
    exceptionTeacher: "",
    exceptionReason: "",
    exceptionEnd: "", // a date the head types; the page proposes none (PC3)
    approval: Campus.form(), // approving a qualification
    waiting: [], // qualifications waiting for approval (REQ-FAC-01, D-27)
    waitingCursor: null,

    init() {
      return Campus.fill(this, async () => {
        const me = await Campus.currentUser();
        this.canEdit = "teaching_load.edit" in me.permissions;
        const terms = await Campus.api("GET", "/faculty/terms?page_size=100");
        this.terms = terms.items.map((item) => item.term);
        await this.read();
        return true; // the parts have their own empty messages
      });
    },

    // The term form's "Show" button.
    show() {
      return Campus.fill(this, async () => {
        await this.read();
        return true;
      });
    },

    // The load of the term; for the head also the open courses and the waiting qualifications.
    async read() {
      const query = new URLSearchParams({ term: this.term });
      this.load = await Campus.api("GET", "/faculty/load?" + query);
      if (!this.canEdit) return; // the API answers 403 to the other roles
      await this.propose();
      const waiting = new URLSearchParams({ status: "waiting", page_size: 100 });
      const page = await Campus.api("GET", "/teacher-qualifications?" + waiting);
      this.waiting = page.items;
      this.waitingCursor = page.next_cursor;
    },

    // "Propose" (REQ-FAC-06): the server's proposal for each open group, with the typed
    // laboratory groups and the chosen section. Nothing is recorded by it.
    propose() {
      return Campus.fill(this.openPart, async () => {
        const query = { term: this.term };
        if (this.sectionId) query.section_id = this.sectionId;
        if (this.groups) query.groups = this.groups;
        this.proposals = await Campus.api("GET", "/faculty/proposals?" + new URLSearchParams(query));
        const rows = this.proposals.proposal;
        if (!this.sectionId) this.sections = this.distinct(rows, "section_id", "section_name");
        this.courses = this.distinct(rows, "course_id", "course_name");
        return rows.length > 0;
      });
    },

    // [{id, name}] of the rows' values, once each, in the API's order.
    distinct(rows, idKey, nameKey) {
      const found = [];
      for (const row of rows) {
        if (!found.some((each) => each.id === row[idKey])) {
          found.push({ id: row[idKey], name: row[nameKey] });
        }
      }
      return found;
    },

    breadcrumb() {
      return `Faculty > ${this.load.term}`;
    },

    // A choice in a list is its place there (the page's own value); these keep the API's id.
    idAt(list, index) {
      return index === "" ? "" : list[Number(index)].id;
    },

    pickSection(index) {
      this.sectionId = this.idAt(this.sections, index);
    },

    pickExceptionTeacher(index) {
      const teachers = this.ownTeachers().map((row) => ({ id: row.teacher_id }));
      this.exceptionTeacher = this.idAt(teachers, index);
    },

    pickCourse(index) {
      this.courseId = this.idAt(this.courses, index);
      return this.chooseCourse();
    },

    // "Choose a course": the teachers approved for it in any department (K-44 R14).
    async chooseCourse() {
      this.qualified = null;
      this.qualifiedPart.state = "";
      if (!this.courseId) return;
      return Campus.fill(this.qualifiedPart, async () => {
        const query = { course_id: this.courseId, status: "approved", page_size: 100 };
        const page = await Campus.api("GET", "/teacher-qualifications?" + new URLSearchParams(query));
        this.qualified = page.items.map((item) => item.teacher_id);
        return this.qualified.length > 0;
      });
    },

    courseName() {
      const course = this.courses.find((each) => each.id === this.courseId);
      return course ? course.name : "";
    },

    nobodyQualified() {
      return `Nobody is qualified for ${this.courseName()}`; // PRD CI-S5 error
    },

    isQualified(row) {
      return this.qualified !== null && this.qualified.includes(row.teacher_id);
    },

    // The bars, in the API's order; "Qualified only" keeps the marked ones.
    shownTeachers() {
      const rows = this.load ? this.load.teachers : [];
      return this.qualifiedOnly && this.qualified !== null
        ? rows.filter((row) => this.isQualified(row))
        : rows;
    },

    // The open course groups, of the chosen course only when one is chosen.
    openRows() {
      const rows = this.proposals ? this.proposals.proposal : [];
      return this.courseId ? rows.filter((row) => row.course_id === this.courseId) : rows;
    },

    // Other ways to share the groups (D-08); each row is assigned with its own button (OQ9 A).
    alternatives() {
      return this.proposals ? this.proposals.alternatives : [];
    },

    optionName(number) {
      return `Option ${number + 1}`;
    },

    barText(row) {
      const free = row.free_hours ?? "-";
      return `Total ${row.total}: teaching ${row.teaching_hours}, other duties ${row.other_duties}, free ${free}`;
    },

    limitText(row) {
      return row.weekly_limit === null ? "No weekly limit is approved." : `Limit ${row.weekly_limit}`;
    },

    notes(row) {
      const notes = [];
      if (row.shared) notes.push("Shared with another department");
      if (row.above_limit) notes.push("Above the weekly limit.");
      if (row.exception_until) notes.push(`Approved exception until ${row.exception_until}.`);
      return notes;
    },

    // Drawing only: a bar's length is the larger of the teacher's limit and total, and each
    // part of it (teaching, other duties, free hours) takes its share of that length.
    share(hours, row) {
      const scale = Math.max(row.weekly_limit ?? 0, row.total);
      return scale > 0 ? Math.round((10000 * Math.max(hours ?? 0, 0)) / scale) / 100 : 0;
    },

    segment(row, field) {
      return { width: `${this.share(row[field], row)}%` };
    },

    limitLine(row) {
      return { left: `${this.share(row.weekly_limit, row)}%` };
    },

    teacherName(teacherId) {
      const row = this.load.teachers.find((each) => each.teacher_id === teacherId);
      return row ? row.name : "A teacher not shown here";
    },

    reportLine(report) {
      const name = this.teacherName(report.teacher_id);
      return `${name}, ${Campus.shortTime(report.created_at)}: ${report.note}`;
    },

    groupName(label) {
      return label === "*" ? "Whole section" : `Group ${label}`;
    },

    // A course group's section and group, in one cell of the courses table (F06).
    sectionAndGroup(row) {
      return `${row.section_name}, ${this.groupName(row.group_label)}`;
    },

    assignmentLine(line) {
      const hours = Campus.count(line.hours, "hour", "hours");
      return `${line.course_name}, ${this.sectionAndGroup(line)}: ${hours}`;
    },

    waitingLine(item) {
      return `${item.teacher_name} for ${item.course_name}`;
    },

    assignLabel(row) {
      return `Assign ${row.teacher_name}`;
    },

    proposalText(row) {
      if (row.teacher_id === null) return `Nobody is qualified for ${row.course_name}`;
      const after = Campus.count(row.load_after, "hour", "hours");
      return `${row.teacher_name}: ${row.load_before} to ${after}`;
    },

    // "Assign" (REQ-FAC-03, REQ-FAC-05, REQ-FAC-07): the server checks the limit and the
    // qualification; the new total comes from the load read again.
    assign(row) {
      return Campus.send(this.action, async () => {
        const body = {
          term: this.term,
          course_id: row.course_id,
          section_id: row.section_id,
          group_label: row.group_label,
          teacher_id: row.teacher_id,
        };
        await Campus.api("POST", "/teaching-assignments", { json: body });
        await this.read();
        const where = row.group_label === "*" ? row.section_name : row.group_label;
        const done = `${row.teacher_name} assigned to ${where}.`;
        const now = this.load.teachers.find((each) => each.teacher_id === row.teacher_id);
        return now ? `${done} New total ${Campus.count(now.total, "hour", "hours")}.` : done;
      });
    },

    // The teachers of the head's own department: an exception is recorded for them only.
    ownTeachers() {
      return this.load ? this.load.teachers.filter((row) => !row.shared) : [];
    },

    // "Request exception" (OQ12 A): the head records an approved exception in one step, with a
    // reason and an end date (REQ-FAC-03, REQ-GEN-04). Before sending (browser run 4, D01): a
    // field left blank sends nothing and the form names it with its label. Only "filled in" is
    // checked here; the API checks every value.
    async recordException() {
      const fields = [
        [this.exceptionTeacher, "teacher"],
        [this.exceptionReason.trim(), "reason for exception"],
        [this.exceptionEnd, "last day of the exception"],
      ];
      const missing = fields.filter(([value]) => value === "").map(([, words]) => words);
      if (missing.length > 0) {
        this.exceptionForm.done = "";
        this.exceptionForm.error = `Still to fill in: ${missing.join(", ")}.`;
        return;
      }
      return Campus.send(this.exceptionForm, async () => {
        const body = {
          teacher_id: this.exceptionTeacher,
          reason: this.exceptionReason,
          end_date: this.exceptionEnd,
        };
        const made = await Campus.api("POST", "/load-exceptions", { json: body });
        await this.read();
        const name = this.teacherName(made.teacher_id);
        return `Exception recorded for ${name} until ${made.end_date}. It is approved.`;
      });
    },

    // Approve a qualification the system administrator added (REQ-FAC-01, D-27).
    approve(item) {
      return Campus.send(this.approval, async () => {
        const path = `/teacher-qualifications/${encodeURIComponent(item.id)}/approve`;
        await Campus.api("POST", path, { ifMatch: item.version });
        await this.read();
        return `${item.teacher_name} is approved for ${item.course_name}.`;
      });
    },

    // "Show more" (PC9): the next page of waiting qualifications.
    moreWaiting() {
      return Campus.send(this.approval, async () => {
        const query = { status: "waiting", page_size: 100, cursor: this.waitingCursor };
        const page = await Campus.api("GET", "/teacher-qualifications?" + new URLSearchParams(query));
        this.waiting = [...this.waiting, ...page.items];
        this.waitingCursor = page.next_cursor;
        return "";
      });
    },
  }));
});
