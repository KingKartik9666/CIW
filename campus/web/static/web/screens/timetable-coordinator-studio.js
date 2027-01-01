// "Timetable studio" (REQ-GEN-14; PRD screen CI-S4): the versions of a term, the weekly grid
// of the open version by section, teacher or room, its stored conflicts, and the actions on a
// draft: create, check, generate, repair, move, lock, compare and submit (REQ-TT-01 to
// REQ-TT-10). The registrar approves or rejects a submitted version through core's approvals
// (REQ-GEN-04, D-07). The API decides every rule and who may do what; the page shows its
// answers and sends what the person chose (campus/web/CLAUDE.md, PC1).
"use strict";

const DAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"];

// The page's words for the generation's `stopped_by` codes (REQ-TT-04; PC10: the codes are the
// timetable domain's, pinned by test_timetable_coordinator_studio.py). A search that ran to its
// end met no limit, so it has no "Stopped by" words (browser run 3 C11).
const STOPPED_BY = {
  placed_all: "",
  no_more_choices: "no place was left for the rest",
  step_limit: "the step limit",
  time_limit: "the 60-second time limit",
};

// A plain name for each conflict code of the checker (REQ-TT-05) and each reason a repair
// gives (REQ-TT-07), shown instead of the code (browser run 1 F11; words from docs/02 §6.1,
// T-08 and T-18). PC10: the codes are the timetable domain's, pinned by
// test_timetable_coordinator_studio.py.
const CODE_NAMES = {
  TEACHER_CLASH: "Teacher in two places at once",
  ROOM_CLASH: "Room used twice at once",
  GROUP_CLASH: "Students in two places at once",
  ROOM_CAPACITY: "Room too small",
  ROOM_TYPE: "Room type does not fit the course",
  NOT_QUALIFIED: "Teacher not qualified for the course",
  TEACHER_UNAVAILABLE: "Teacher not available in that slot",
  LOAD_LIMIT: "Load above the weekly limit",
  NO_FREE_CELL: "No free place for a meeting",
  MAX_CHANGES: "More changes needed than allowed",
  SEARCH_LIMIT: "The search stopped at its limit",
};

const APPROVAL_KIND = "timetable_version"; // core approvals of a version (D-07; PC10)

document.addEventListener("alpine:init", () => {
  Alpine.data("timetableCoordinatorStudio", () => ({
    ...Campus.part(),
    term: "2027-JAN", // lock L37, the build's term; the person may type or pick another
    terms: [], // the terms GET /faculty/terms names, for the term box (OQ4 C)
    can: { edit: false, publish: false }, // from /me.permissions keys (PC1)
    versions: [], // the term's versions, oldest first (the API's order)
    versionsCursor: null,
    frame: { rooms: [], slots: [], sections: [] }, // what the grid is drawn on
    opened: null, // the open version
    meetings: [], // its meetings, for the whole version or the chosen view
    teachers: [], // [{id, name}] of the whole version's meetings, for "view by teacher"
    conflicts: [], // its stored conflicts (REQ-TT-05)
    view: "", // "", "section", "teacher" or "room" (the API's view words)
    viewId: "",
    onlyConflicts: false,
    chosen: null, // the meeting whose panel is open
    cellsPart: { state: "", error: "" }, // no meeting chosen yet: nothing to show
    cells: [], // the chosen meeting's allowed cells
    picked: [], // places in `conflicts` picked for "Repair selected"
    allowSplit: false,
    maxChanges: "", // blank: no maximum
    repairKey: "", // the Idempotency-Key of the repair being asked for
    job: { id: "", kind: "", words: "", text: "", note: "" }, // the job being watched (PC5)
    unplaced: [], // what the last generation could not place
    problems: [], // why the last repair found none
    names: {}, // teacher and course names of the term's load, by ID, for a job's lists
    comparePart: { state: "", error: "" }, // nothing compared yet
    comparison: null,
    compareWith: "", // "": the baseline (W-13)
    approval: null, // the pending approval of the open version, for the registrar
    note: "", // the registrar's note with a decision (OQ7 A: optional)
    noticesLink: "", // after publishing: the prepared notice is on Staff notices (OQ15 A)
    action: Campus.form(), // the coordinator's actions
    decision: Campus.form(), // the registrar's Approve or Reject

    init() {
      return Campus.fill(this, async () => {
        const me = await Campus.currentUser();
        this.can = {
          edit: "timetable_drafts.edit" in me.permissions,
          publish: "timetable.publish" in me.permissions,
        };
        const terms = await Campus.api("GET", "/faculty/terms?page_size=100");
        this.terms = terms.items.map((item) => item.term);
        await this.readVersions();
        this.frame = await Campus.api("GET", "/timetable-frame");
        return this.openLast();
      });
    },

    // The term form's "Show" button.
    show() {
      return Campus.fill(this, async () => {
        await this.readVersions();
        return this.openLast();
      });
    },

    async readVersions() {
      const query = new URLSearchParams({ term: this.term, page_size: 100 });
      const page = await Campus.api("GET", "/timetables?" + query);
      this.versions = page.items;
      this.versionsCursor = page.next_cursor;
    },

    // "Show more" (PC9): the next page of versions.
    moreVersions() {
      return Campus.send(this.action, async () => {
        const query = { term: this.term, page_size: 100, cursor: this.versionsCursor };
        const page = await Campus.api("GET", "/timetables?" + new URLSearchParams(query));
        this.versions = [...this.versions, ...page.items];
        this.versionsCursor = page.next_cursor;
        return "";
      });
    },

    // OQ1 A: the last version of the list, the highest number; false when there is none.
    async openLast() {
      this.opened = null;
      if (this.versions.length === 0) return false;
      await this.open(this.versions[this.versions.length - 1].id);
      return true;
    },

    // The chosen view stays: sections, teachers and rooms are the same in every version.
    async open(id) {
      this.chosen = null;
      this.comparison = null;
      this.unplaced = []; // the last job's lists belong to the version it ran on
      this.problems = [];
      this.comparePart.state = "";
      this.compareWith = ""; // a repair's change list is against the baseline (S4-24)
      this.decision.done = ""; // a decision's words belong to the version decided
      this.decision.error = "";
      this.noticesLink = "";
      await this.read(id);
    },

    // A version is its address under /timetables.
    path(id) {
      return "/timetables/" + encodeURIComponent(id);
    },

    // The version's meetings, its stored conflicts and, for the registrar, its approval.
    async read(id) {
      await this.readMeetings(id);
      await this.readConflicts(id);
      if (this.can.publish) await this.findApproval();
    },

    async readConflicts(id) {
      const stored = await Campus.api("GET", this.path(id) + "/conflicts");
      this.conflicts = stored.conflicts;
      this.picked = []; // places in the list just replaced
    },

    // The whole version until a view has both its kind and its record (the API needs both).
    async readMeetings(id) {
      const viewed = this.view !== "" && this.viewId !== "";
      const query = viewed ? "?" + new URLSearchParams({ view: this.view, id: this.viewId }) : "";
      const detail = await Campus.api("GET", this.path(id) + query);
      this.opened = detail.timetable;
      this.meetings = detail.meetings;
      if (!viewed) this.teachers = this.distinctTeachers(detail.meetings);
    },

    distinctTeachers(meetings) {
      const found = [];
      for (const meeting of meetings) {
        if (!found.some((each) => each.id === meeting.teacher_id)) {
          found.push({ id: meeting.teacher_id, name: meeting.teacher_name });
        }
      }
      return found;
    },

    // OQ6 A: the registrar's pending approvals, page by page, until the open version's.
    async findApproval() {
      this.approval = null;
      let cursor = null;
      do {
        const query = { status: "pending", page_size: 100 };
        if (cursor) query.cursor = cursor;
        const page = await Campus.api("GET", "/approvals?" + new URLSearchParams(query));
        const mine = (item) => item.kind === APPROVAL_KIND && item.object_id === this.opened.id;
        this.approval = page.items.find(mine) || null;
        cursor = page.next_cursor;
      } while (this.approval === null && cursor);
    },

    // A choice in a list is its place there (the page's own value); these keep the API's id.
    idAt(list, index) {
      return index === "" ? "" : list[Number(index)].id;
    },

    pickVersion(index) {
      return Campus.fill(this, async () => {
        await this.open(this.idAt(this.versions, index));
        return true;
      });
    },

    isOpen(item) {
      return this.opened !== null && item.id === this.opened.id;
    },

    versionName(item) {
      return `Version ${item.number} (${item.status})`;
    },

    // A choice in the version lists: the open version as the API last answered for it (after
    // a submit or a decision), the others as the list gave them.
    versionChoice(item) {
      return this.versionName(this.isOpen(item) ? this.opened : item);
    },

    breadcrumb() {
      const opened = this.opened;
      return `Timetable > ${opened.term} > Version ${opened.number} (${opened.status})`;
    },

    // OQ2 A: the version's status is read for two lines only, and hides no control.
    // D-29: a rejected version is a draft again, with the registrar's note.
    noteText() {
      const note = this.opened.registrar_note;
      return this.opened.status === "draft" && note ? `Registrar's note: ${note}` : "";
    },

    // S4-29: the coordinator's words while the registrar decides.
    waitingText() {
      return this.can.edit && this.opened.status === "submitted" ? "Waiting for the registrar." : "";
    },

    // "View by section, teacher or room" (OQ5 A): the server filters by `view` and `id`.
    pickView(kind) {
      this.view = kind;
      this.viewId = "";
      return kind ? Promise.resolve() : this.changeView();
    },

    pickViewRecord(index) {
      this.viewId = this.idAt(this.viewChoices(), index);
      return this.viewId ? this.changeView() : Promise.resolve();
    },

    viewChoices() {
      if (this.view === "section") return this.frame.sections;
      if (this.view === "teacher") return this.teachers;
      if (this.view === "room") return this.frame.rooms;
      return [];
    },

    changeView() {
      return Campus.fill(this, async () => {
        await this.readMeetings(this.opened.id);
        return true;
      });
    },

    // Days across: Monday to Friday, and a later day only when a slot or meeting has it.
    days() {
      const used = [...this.frame.slots, ...this.meetings].map((each) => each.day);
      const last = Math.max(4, ...used);
      return Array.from({ length: last + 1 }, (_, day) => day);
    },

    // C13: every day header asks for the same share of the grid's width, one share for each
    // column with Period, so a day with no meeting keeps its width. An object, which Alpine
    // adds to the header's own padding.
    dayStyle() {
      return { width: `${100 / (this.days().length + 1)}%` };
    },

    // Slots down: each period of the frame once, in the frame's order.
    periods() {
      return [...new Set(this.frame.slots.map((slot) => slot.period))];
    },

    periodName(period) {
      const slot = this.frame.slots.find((each) => each.period === period);
      const name = `Period ${period + 1}`;
      return slot ? `${name}, ${slot.starts_at.slice(0, 5)}` : name;
    },

    dayName(day) {
      return DAY_NAMES[day];
    },

    groupName(label) {
      return label === "*" ? "Whole section" : `Group ${label}`;
    },

    // The meetings shown: all of them, or those in a stored conflict ("only conflicts").
    shown() {
      return this.onlyConflicts
        ? this.meetings.filter((meeting) => this.inConflict(meeting))
        : this.meetings;
    },

    // The meetings of one cell: a meeting of several hours fills each of its periods.
    cell(day, period) {
      return this.shown().filter(
        (meeting) =>
          meeting.day === day && meeting.period <= period && period < meeting.period + meeting.hours,
      );
    },

    inConflict(meeting) {
      return this.conflicts.some((conflict) => conflict.meeting_ids.includes(meeting.id));
    },

    // A meeting's card: words, never colour alone (CI-M2 J: a red edge and an icon).
    cardLines(meeting) {
      const lines = [
        meeting.course_name,
        `${meeting.section_name}, ${this.groupName(meeting.lab_group)}`,
        meeting.room_name,
        meeting.teacher_name,
      ];
      if (meeting.locked) lines.push("Locked");
      if (this.inConflict(meeting)) lines.push("Conflict");
      return lines;
    },

    cardStyle(meeting) {
      return this.inConflict(meeting) ? { borderLeft: "4px solid var(--pico-del-color)" } : {};
    },

    whenText(meeting) {
      return `${this.dayName(meeting.day)} ${meeting.starts_at.slice(0, 5)}`;
    },

    meetingName(id) {
      const meeting = this.meetings.find((each) => each.id === id);
      if (!meeting) return "A meeting not shown here";
      const group = `${meeting.section_name}, ${this.groupName(meeting.lab_group)}`;
      return `${meeting.course_name}, ${group}: ${this.whenText(meeting)}, ${meeting.room_name}`;
    },

    // A number of a conflict or problem, with a name where the page has one: a teacher or
    // course is named by its ID (T3), a day is 0 for Monday, a period 0 for the first.
    detailValue(key, value) {
      const meeting = (field) => this.meetings.find((each) => each[field] === value);
      if (key === "teacher") return meeting("teacher_id")?.teacher_name ?? this.names[value] ?? value;
      if (key === "course") return meeting("course_id")?.course_name ?? this.names[value] ?? value;
      if (key === "section") {
        return this.frame.sections.find((each) => each.id === value)?.name ?? value;
      }
      if (key === "day") return this.dayName(value);
      if (key === "period") return value + 1;
      return value;
    },

    detailWords(details) {
      return Object.entries(details)
        .map(([key, value]) => `${key} ${this.detailValue(key, value)}`)
        .join(", ");
    },

    // A code's plain name; a code the page has no name for shows as it is.
    codeName(code) {
      return CODE_NAMES[code] || code;
    },

    conflictText(conflict) {
      return `${this.codeName(conflict.code)}: ${this.detailWords(conflict.details)}`;
    },

    conflictMeetings(conflict) {
      return conflict.meeting_ids.map((id) => this.meetingName(id));
    },

    problemText(problem) {
      const { code, ...details } = problem;
      return `${this.codeName(code)}: ${this.detailWords(details)}`;
    },

    unplacedText(item) {
      const course = this.detailValue("course", item.course_id);
      const section = this.detailValue("section", item.section_id);
      const teacher = this.detailValue("teacher", item.teacher_id);
      const group = this.groupName(item.group_label);
      const hours = Campus.count(item.hours, "hour", "hours");
      return `${course}, ${section}, ${group}, ${teacher}: ${hours}`;
    },

    // "Choose a meeting, see possible cells": the panel shows the meeting's conflicts, and for
    // the coordinator the cells where a hand move would be saved (`allowed`, REQ-TT-06).
    choose(meeting) {
      this.chosen = meeting;
      this.cells = [];
      this.cellsPart.state = "";
      if (!this.can.edit) return Promise.resolve();
      return Campus.fill(this.cellsPart, async () => {
        const path = `/meetings/${encodeURIComponent(meeting.id)}/cells`;
        const answer = await Campus.api("GET", path);
        this.cells = answer.cells.filter((cell) => cell.allowed);
        return this.cells.length > 0;
      });
    },

    closePanel() {
      this.chosen = null;
    },

    chosenConflicts() {
      return this.conflicts.filter((conflict) => conflict.meeting_ids.includes(this.chosen.id));
    },

    cellText(cell) {
      const slot = this.frame.slots.find((each) => each.id === cell.slot_id);
      const room = this.frame.rooms.find((each) => each.id === cell.room_id);
      const time = slot ? slot.starts_at.slice(0, 5) : `period ${cell.period + 1}`;
      return `${this.dayName(cell.day)} ${time}, ${room ? room.name : cell.room_id}`;
    },

    // Someone else saved the version first (409 VERSION_CHANGED): read it again, so the
    // next try sends its new version (TR-API-03, REQ-TT-10); the refusal's words still show.
    async afresh(error) {
      if (error.code === "VERSION_CHANGED") await this.read(this.opened.id);
      throw error;
    },

    // "Move here": the server refuses a move that breaks a hard rule, with the reason.
    move(cell) {
      return Campus.send(this.action, async () => {
        const path = `/meetings/${encodeURIComponent(this.chosen.id)}`;
        const body = { slot_id: cell.slot_id, room_id: cell.room_id };
        const options = { json: body, ifMatch: this.opened.version };
        const moved = await Campus.api("PATCH", path, options).catch((e) => this.afresh(e));
        await this.read(this.opened.id);
        this.chosen = null;
        const meeting = moved.meeting;
        const when = `${this.dayName(meeting.day)} at ${meeting.starts_at.slice(0, 5)}`;
        return `Meeting moved. ${meeting.course_name} is now on ${when} in ${meeting.room_name}.`;
      });
    },

    // PC1 (b): Lock or Unlock, from the shown `locked`.
    lockLabel() {
      return this.chosen.locked ? "Unlock" : "Lock";
    },

    setLock() {
      return Campus.send(this.action, async () => {
        const action = this.chosen.locked ? "unlock" : "lock";
        const path = `/meetings/${encodeURIComponent(this.chosen.id)}/${action}`;
        const options = { ifMatch: this.opened.version };
        const answer = await Campus.api("POST", path, options).catch((e) => this.afresh(e));
        this.opened = answer.timetable;
        const changed = answer.meeting;
        this.meetings = this.meetings.map((each) => (each.id === changed.id ? changed : each));
        this.chosen = changed;
        return changed.locked ? "Meeting locked." : "Meeting unlocked.";
      });
    },

    // "Create a draft" (REQ-TT-01): the new version opens.
    createDraft() {
      return Campus.send(this.action, async () => {
        const made = await Campus.api("POST", "/timetables", { json: { term: this.term } });
        await Campus.fill(this, async () => {
          await this.readVersions();
          await this.open(made.id);
          return true;
        });
        return `Version ${made.number} created as a draft.`;
      });
    },

    // "Check" (REQ-TT-05): the checker runs and its conflicts are stored.
    check() {
      return Campus.send(this.action, async () => {
        const path = this.path(this.opened.id) + "/check";
        const options = { ifMatch: this.opened.version };
        const answer = await Campus.api("POST", path, options).catch((e) => this.afresh(e));
        this.opened = answer.timetable;
        this.conflicts = answer.conflicts;
        this.picked = [];
        const conflicts = Campus.count(answer.conflicts.length, "hard conflict", "hard conflicts");
        return `Check done: ${conflicts}.`;
      });
    },

    // AC-TT-04, OQ3 B: the PRD's sentence for each ROOM_HOURS problem of the pre-check, from
    // the API's numbers ("available 30, needed 34, room_type laboratory").
    roomHoursWords(error) {
      const sentences = [];
      for (const field of error.fields) {
        if (field.name !== "ROOM_HOURS") continue;
        const numbers = Object.fromEntries(field.problem.split(", ").map((pair) => pair.split(" ")));
        const type = numbers.room_type.charAt(0).toUpperCase() + numbers.room_type.slice(1);
        sentences.push(`${type} hours needed: ${numbers.needed}. Available: ${numbers.available}.`);
      }
      return sentences.join(" ");
    },

    // "Generate" (REQ-TT-02, REQ-TT-03): the pre-check answers at once; then a job places the
    // missing meetings and the page watches it (PC5).
    generate() {
      return Campus.send(this.action, async () => {
        const path = this.path(this.opened.id) + "/generate";
        let accepted;
        try {
          accepted = await Campus.api("POST", path, { ifMatch: this.opened.version });
        } catch (error) {
          const words = error.code === "NOT_SOLVABLE" ? this.roomHoursWords(error) : "";
          if (words) error.message = `${words} ${error.message}`;
          return this.afresh(error);
        }
        const job = await this.watch(accepted.job_id, "generate", "Placing meetings");
        return this.ended(job);
      });
    },

    // "Repair selected" (REQ-TT-07): the picked conflicts as the check returned them. One
    // Idempotency-Key per action, sent again when the server could not answer (TR-API-04).
    repair() {
      return Campus.send(this.action, async () => {
        const conflicts = this.picked.map((index) => ({
          code: this.conflicts[index].code,
          meeting_ids: this.conflicts[index].meeting_ids,
        }));
        const maxChanges = this.maxChanges === "" ? null : Number(this.maxChanges);
        const body = { conflicts, allow_split: this.allowSplit, max_changes: maxChanges };
        this.repairKey = this.repairKey || Campus.newKey();
        const path = this.path(this.opened.id) + "/repairs";
        const options = { json: body, idempotencyKey: this.repairKey, ifMatch: this.opened.version };
        let accepted;
        try {
          accepted = await Campus.api("POST", path, options);
        } catch (error) {
          if (error.status !== 0 && error.status < 500) this.repairKey = ""; // it was answered
          return this.afresh(error);
        }
        this.repairKey = "";
        const job = await this.watch(accepted.job_id, "repair", "Looking for a repair");
        return this.ended(job);
      });
    },

    togglePick(index) {
      this.picked = this.picked.includes(index)
        ? this.picked.filter((each) => each !== index)
        : [...this.picked, index];
    },

    isPicked(index) {
      return this.picked.includes(index);
    },

    watch(id, kind, words) {
      this.job = { id, kind, words, text: words, note: "" };
      return Campus.watchJob(id, (job, note) => this.showJob(job, note));
    },

    // PRD CI-S4 loading: "Placing meetings: 41 of 64".
    showJob(job, note) {
      const progress = job.progress;
      this.job.text = progress ? `${this.job.words}: ${progress.done} of ${progress.total}` : this.job.words;
      this.job.note = note;
    },

    // PC5 "Check again": the job read once more.
    checkAgain() {
      return Campus.send(this.action, async () => {
        const job = await Campus.api("GET", "/jobs/" + encodeURIComponent(this.job.id));
        this.showJob(job, "");
        return this.ended(job);
      });
    },

    // After a job's last read: nothing yet while it runs. Once it is done or failed, its
    // progress and "Check again" go (browser run 1 F10) and its result or its error shows.
    ended(job) {
      if (job.status !== "done" && job.status !== "failed") return "";
      const kind = this.job.kind;
      this.job = { id: "", kind: "", words: "", text: "", note: "" };
      if (job.status === "failed") {
        throw new Campus.ApiError(0, { error: { message: `The job failed: ${job.error}` } });
      }
      return kind === "generate" ? this.generated(job.result) : this.repaired(job.result);
    },

    // An unplaced meeting may have no meeting in this version to name its teacher and course:
    // the coordinator's load of the term names every teacher and recorded course (REQ-FAC-02).
    async readNames() {
      const query = new URLSearchParams({ term: this.opened.term });
      const load = await Campus.api("GET", "/faculty/load?" + query);
      for (const row of load.teachers) {
        this.names[row.teacher_id] = row.name;
        for (const line of row.assignments || []) this.names[line.course_id] = line.course_name;
      }
    },

    async generated(result) {
      await this.read(this.opened.id);
      if (result.reason) return `Nothing was placed: ${result.reason}.`;
      this.unplaced = result.unplaced;
      if (this.unplaced.length > 0) await this.readNames();
      const conflicts = Campus.count(result.conflicts, "conflict", "conflicts");
      // C11: every meeting of the draft already had a place, so the job placed and listed none.
      if (result.placed === 0 && this.unplaced.length === 0) {
        return `Generation finished: nothing was left to place. The version has ${conflicts}.`;
      }
      const placed = Campus.count(result.placed, "meeting", "meetings");
      const counts =
        `Generation finished: ${placed} placed, ${this.unplaced.length} not placed, ` +
        `${conflicts}.`;
      // A code the page has no words for shows as it is.
      const stopped = STOPPED_BY[result.stopped_by] ?? result.stopped_by;
      return stopped ? `${counts} Stopped by: ${stopped}.` : counts;
    },

    // A repair's result: the new draft opens with its change list, or the reasons none exists.
    async repaired(result) {
      if (result.proposal_id === null) return `No repair was made: ${result.reason}.`;
      this.problems = result.problems;
      if (this.problems.length > 0) await this.readNames();
      if (result.result_id === null) return "No repair exists.";
      await this.readVersions();
      await this.open(result.result_id);
      await this.compare();
      const changed = Campus.count(result.changed, "meeting", "meetings");
      return `Repair ready: version ${this.opened.number} with ${changed} changed.`;
    },

    // "Compare with": the term's other versions; the open one is the version compared (C11).
    compareChoices() {
      return this.versions.filter((item) => !this.isOpen(item));
    },

    pickCompare(index) {
      this.compareWith = this.idAt(this.compareChoices(), index);
    },

    // "Compare versions" (REQ-TT-08, W-13): with the chosen version, or the baseline.
    compare() {
      return Campus.fill(this.comparePart, async () => {
        const query = this.compareWith ? "?" + new URLSearchParams({ with: this.compareWith }) : "";
        this.comparison = await Campus.api("GET", this.path(this.opened.id) + "/compare" + query);
        return this.comparison.removed.length > 0 || this.comparison.added.length > 0;
      });
    },

    // A row of the change list: course, group, day and time, room and teacher.
    changeLine(meeting) {
      const group = `${meeting.section_name}, ${this.groupName(meeting.lab_group)}`;
      const where = `${meeting.room_name}, ${meeting.teacher_name}`;
      return `${meeting.course_name}, ${group}: ${this.whenText(meeting)}, ${where}`;
    },

    comparedText() {
      const other = this.comparison.compared_with;
      if (other === null) return "No baseline: every meeting of this version is listed as added.";
      return `Compared with ${this.versionName(other).toLowerCase()}`;
    },

    // F11: `changed_count` counts the meetings of this version with no identical meeting in
    // the other, the "After (added)" list; the "Before (removed)" list may be longer.
    changedText() {
      const changed = Campus.count(this.comparison.changed_count, "meeting", "meetings");
      const removed = Campus.count(this.comparison.removed.length, "meeting", "meetings");
      return (
        `${changed} changed (After: added or moved in this version). ` +
        `${removed} removed or moved (Before).`
      );
    },

    // "Submit" (REQ-TT-08): the PRD's words with the stored check's count and the count of
    // changed meetings against the baseline (W-13), both read from the API.
    submit() {
      return Campus.send(this.action, async () => {
        const path = this.path(this.opened.id);
        const options = { ifMatch: this.opened.version };
        const submitted = await Campus.api("POST", path + "/submit", options).catch((e) =>
          this.submitRefused(e),
        );
        this.opened = submitted;
        await this.readConflicts(this.opened.id);
        const changes = await Campus.api("GET", path + "/compare");
        const conflicts = Campus.count(this.conflicts.length, "hard conflict", "hard conflicts");
        const changed = Campus.count(changes.changed_count, "meeting", "meetings");
        return `Version ${submitted.number} submitted. ${conflicts}, ${changed} changed`;
      });
    },

    // A submit refused for hard conflicts stored its check first (REQ-TT-08), so the stored
    // conflicts are read again; the refusal's words still show.
    async submitRefused(error) {
      if (error.code === "INVALID_TRANSITION") await this.readConflicts(this.opened.id);
      return this.afresh(error);
    },

    // Approve or Reject (REQ-GEN-04, D-07); approval publishes the version (REQ-TT-08).
    decide(decision) {
      return Campus.send(this.decision, async () => {
        const path = `/approvals/${encodeURIComponent(this.approval.id)}/decision`;
        await Campus.api("POST", path, { json: { decision, note: this.note } });
        this.note = "";
        await this.read(this.opened.id);
        const number = this.opened.number;
        if (decision === "reject") return `Version ${number} was sent back to the coordinator.`;
        if (this.opened.status === "published") this.noticesLink = Campus.link("/app/staff/notices");
        return `Decision recorded: approved. Version ${number} is now ${this.opened.status}.`;
      });
    },
  }));
});
