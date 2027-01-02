// "Registrar's campus overview" (REQ-GEN-14; PRD screen CI-S1; decision note 013).
// The pipeline across the top (counts by stage, W-01), then the stuck list (W-15) and the
// pending approvals (W-08). Every fact comes from the API through Campus.api (app.js): the
// stages, the stuck threshold and who may decide are the API's, never worked out here.
"use strict";

// The six stages of GET /applications/counts, in its order (D-44; a test pins them, PC10).
const STAGES = [
  { key: "new", name: "New" },
  { key: "documents", name: "Documents" },
  { key: "review", name: "Review" },
  { key: "offered", name: "Offered" },
  { key: "enrolled", name: "Enrolled" },
  { key: "closed", name: "Closed" },
];
const PAGE_SIZE = 100; // PC9
const APPLICATION_PAGE = "/app/admissions-officer/application"; // CI-S2, opened with ?no=
// The colour word of each application status the lists show (app.css data-tone; the rule in
// campus/web/CLAUDE.md): every status of the server (REQ-ADM-11; a test pins them, PC10).
const TONE = {
  draft: "quiet",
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
};

// A part of the page: its states (loading, ready, empty, error), the title it gives when it
// fails, and since when it has failed (W-16).
function part(title) {
  return { ...Campus.part(), title, since: "" };
}

// A list part: also its rows, the cursor of the next page and the query that read it (PC9).
function panel(title) {
  return { ...part(title), items: [], next_cursor: null, path: "", params: {} };
}

// OQ-7 B: an approval's label, read from the list of its kind; `matches` finds the item that
// stands for the approval. A fee structure waiting for approval is in no list (W-07).
const LABEL_SOURCES = [
  {
    kind: "notice",
    path: "/notices",
    params: { status: "pending_approval" },
    matches: (item, row) => item.approval_id === row.id,
    label: (item) => `Notice: ${item.subject || item.notice_type}`,
  },
  {
    kind: "setting",
    path: "/settings",
    params: {},
    matches: (item, row) => item.approval_id === row.id,
    label: (item) => `Setting ${item.key}: ${JSON.stringify(item.value)}`,
  },
  {
    kind: "timetable_version",
    path: "/timetables",
    params: {},
    matches: (item, row) => item.id === row.object_id,
    label: (item) => `Timetable ${item.term}, version ${item.number}`,
  },
];

// An approval as the panel shows it: with its short label (OQ-7 A, until a list gives a
// better one), a note and the state of its decision.
function approvalRow(item) {
  const label = `${item.kind}, ${item.object_type} ${item.object_id.slice(0, 8)}`;
  return { ...item, label, note: "", ...Campus.form() };
}

function twoDigits(number) {
  return String(number).padStart(2, "0");
}

document.addEventListener("alpine:init", () => {
  Alpine.data("registrarOverview", () => ({
    ...part("Programmes and intakes"), // none yet is the PRD's empty state
    stages: STAGES,
    intakes: [], // [{id, name}] from the programmes, for the Intake filter
    departments: [], // the programmes' department labels, for the Department filter
    // The filters the person chose. Intake and department are indexes into the two lists
    // above ("" is all), because a page binds only its own values to :value.
    intake: "",
    department: "",
    age: "",
    counts: null, // GET /applications/counts
    pipeline: part("Pipeline"),
    stageList: { ...panel("Applications of the stage"), stage: null }, // the stage clicked
    stuck: panel("Stuck items"),
    approvals: panel("Pending approvals"),
    confirmation: "", // PRD CI-S1 success: the decided item has left the list
    // Whether GET /me lets this person see the overview (B06, PC1); the API checks again.
    // `known` is false until /me answers, so no sentence about the role shows before then.
    can: { known: false, see: false },

    // Who may see it first, then the pipeline, then the lists (PRD CI-S1).
    async init() {
      await this.fill(this, async () => {
        const permissions = (await Campus.currentUser()).permissions;
        // The programmes, counts and lists are office records: the API serves them only
        // to applications.view with scope "all" (docs/02 §3), so no other role reads them.
        const see = (permissions["applications.view"] || []).includes("all");
        this.can = { known: true, see };
        return see ? this.readProgrammes() : true;
      });
      if (this.state === "empty" || (this.can.known && !this.can.see)) return;
      await this.loadPipeline();
      await Promise.all([this.loadStuck(), this.loadApprovals()]);
    },

    // The filters changed: the counts, the stuck list and an open stage list again.
    async show() {
      await this.loadPipeline();
      await Promise.all([this.loadStuck(), this.stageList.stage && this.loadStage()]);
    },

    // Every programme, page after page: their intakes and departments are the choices.
    async readProgrammes() {
      const programmes = [];
      let cursor = null;
      do {
        const params = { page_size: PAGE_SIZE };
        if (cursor) params.cursor = cursor;
        const page = await Campus.api("GET", "/programmes?" + new URLSearchParams(params));
        programmes.push(...page.items);
        cursor = page.next_cursor;
      } while (cursor);
      this.intakes = programmes.flatMap((programme) =>
        programme.intakes.map((intake) => ({
          id: intake.id,
          name: `${programme.code}, ${intake.label}`,
        })),
      );
      const labels = programmes.map((programme) => programme.department).filter(Boolean);
      this.departments = [...new Set(labels)]; // each once, in the API's order
      return programmes.length > 0;
    },

    // The counts take the intake and the department (D-53).
    loadPipeline() {
      const params = {};
      if (this.intake !== "") params.intake_id = this.intakes[Number(this.intake)].id;
      if (this.department !== "") params.department = this.departments[Number(this.department)];
      const query = new URLSearchParams(params).toString();
      return this.fill(this.pipeline, async () => {
        this.counts = await Campus.api("GET", "/applications/counts" + (query && "?" + query));
        return true;
      });
    },

    count(stage) {
      return this.counts === null ? "" : this.counts[stage.key];
    },

    // The application lists take the intake and the age, not the department (OQ-8 A).
    listParams(first) {
      const params = { ...first, page_size: PAGE_SIZE };
      if (this.intake !== "") params.intake_id = this.intakes[Number(this.intake)].id;
      if (this.age !== "") params.waiting_days_gt = this.age;
      return params;
    },

    openStage(stage) {
      this.stageList.stage = stage;
      return this.loadStage();
    },

    loadStage() {
      const params = this.listParams({ stage: this.stageList.stage.key });
      return this.readList(this.stageList, "/applications", params);
    },

    // Stuck applications: the threshold is the API's own setting (W-15).
    loadStuck() {
      return this.readList(this.stuck, "/applications", this.listParams({ stuck: "true" }));
    },

    // The approvals this person may decide; the API lists no other (W-08).
    loadApprovals() {
      return this.readList(this.approvals, "/approvals", { page_size: PAGE_SIZE });
    },

    // The first page of a list panel.
    readList(list, path, params) {
      return this.fill(list, async () => {
        const page = await Campus.api("GET", path + "?" + new URLSearchParams(params));
        const items = await this.rowsOf(list, page.items);
        Object.assign(list, { items, next_cursor: page.next_cursor, path, params });
        return items.length > 0;
      });
    },

    // "Show more": the next page, added below the rows shown (PC9).
    more(list) {
      return this.fill(list, async () => {
        const params = { ...list.params, cursor: list.next_cursor };
        const page = await Campus.api("GET", list.path + "?" + new URLSearchParams(params));
        list.items.push(...(await this.rowsOf(list, page.items)));
        list.next_cursor = page.next_cursor;
        return true;
      });
    },

    // The rows a page of `list` shows: an approval also gets its label and decision form.
    async rowsOf(list, items) {
      if (list !== this.approvals) return items;
      const rows = items.map(approvalRow);
      for (const source of LABEL_SOURCES) {
        const waiting = rows.filter((row) => row.kind === source.kind);
        if (waiting.length > 0) await this.addLabels(source, waiting);
      }
      return rows;
    },

    async addLabels(source, rows) {
      try {
        const params = { ...source.params, page_size: PAGE_SIZE };
        const page = await Campus.api("GET", source.path + "?" + new URLSearchParams(params));
        for (const row of rows) {
          const item = page.items.find((each) => source.matches(each, row));
          if (item) row.label = source.label(item);
        }
      } catch {
        // The short label stays (OQ-7: a list that cannot be read falls back to it).
      }
    },

    // Approve or reject one item; the API checks who may decide (REQ-GEN-04). Afterwards
    // the list is read again, so the decided item leaves it.
    decide(row, decision) {
      this.confirmation = "";
      return Campus.send(row, async () => {
        const path = `/approvals/${encodeURIComponent(row.id)}/decision`;
        await Campus.api("POST", path, { json: { decision, note: row.note } });
        this.confirmation = `${decision === "approve" ? "Approved" : "Rejected"}: ${row.label}.`;
        await this.loadApprovals();
        return "";
      });
    },

    // Campus.fill, and W-16: a failed part names itself and says since when the page has
    // seen it fail (the first failure in a row, on this browser's clock).
    async fill(target, load) {
      await Campus.fill(target, load);
      if (target.state !== "error") {
        target.since = "";
        return;
      }
      target.since = target.since || this.clock();
      target.error = `${target.title} could not be loaded since ${target.since}. ${target.error}`;
    },

    now() {
      return new Date();
    },

    // The time now as YYYY-MM-DD HH:MM in this browser's zone (pg-rulings PG-REG OQ-12 A).
    clock() {
      const time = this.now();
      const month = twoDigits(time.getMonth() + 1);
      const day = `${time.getFullYear()}-${month}-${twoDigits(time.getDate())}`;
      return `${day} ${twoDigits(time.getHours())}:${twoDigits(time.getMinutes())}`;
    },

    // An application's status in plain words (browser run 3 C04): "in_review" is "In review".
    statusWords(status) {
      const words = status.replaceAll("_", " ");
      return words.charAt(0).toUpperCase() + words.slice(1);
    },

    // The status's colour word: the status only picks a key of the page's own table.
    tone(row) {
      return Object.hasOwn(TONE, row.status) ? TONE[row.status] : "";
    },

    // "Open": the application page, where the offer is decided (D-07, OQ-2).
    openLink(row) {
      return Campus.link(APPLICATION_PAGE, { no: row.application_no });
    },

    shortTime(text) {
      return Campus.shortTime(text);
    },
  }));

  // A panel's own states for the states.html include inside it: x-data="overviewPanel(stuck)"
  // makes that panel's state and error the ones the include shows.
  Alpine.data("overviewPanel", (part) => part);
});
