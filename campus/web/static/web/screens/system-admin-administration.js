// "Administration and audit history" (REQ-GEN-14; PRD screen CI-S8; decision note 013).
// One page for the system administrator and the registrar: its tabs follow the permissions
// in GET /me (pg-rulings PG-REG OQ-9 A), and each tab is its own component, loaded when it
// is opened. Every fact comes from the API through Campus.api (app.js); the API decides who
// may do what, so a refusal shows the API's words.
"use strict";

const PAGE_SIZE = 100; // PC9
const THIS_PAGE = "/app/system-admin/administration";

// The tabs (PRD CI-S8) and the permission keys of /me that open their routes.
const TABS = [
  { key: "users", title: "Users", needs: ["users.manage"] },
  { key: "programmes", title: "Programmes", needs: ["applications.view", "master_data.import"] },
  { key: "fee-structures", title: "Fee structures", needs: ["fee_structures.view"] },
  { key: "rules", title: "Rules", needs: ["settings.view"] },
  { key: "history", title: "History", needs: ["audit.read"] },
];

// The API's role names and user statuses (campus/accounts/models.py; a test pins them, PC10).
const ROLES = [
  { value: "admissions_officer", name: "Admissions officer" },
  { value: "registrar", name: "Registrar" },
  { value: "accounts_officer", name: "Accounts officer" },
  { value: "finance_head", name: "Finance head" },
  { value: "timetable_coordinator", name: "Timetable coordinator" },
  { value: "head_of_department", name: "Head of department" },
  { value: "teacher", name: "Teacher" },
  { value: "campus_admin", name: "Campus admin" },
  { value: "placement_officer", name: "Placement officer" },
  { value: "applicant", name: "Applicant" },
  { value: "student", name: "Student" },
  { value: "guardian", name: "Guardian" },
  { value: "system_admin", name: "System admin" },
];
const USER_STATUSES = ["invited", "active", "disabled"];
// The colour word of each status the page shows (app.css data-tone; the rule in
// campus/web/CLAUDE.md): the users' statuses and the rules' (the server's SettingStatus);
// a test pins them, PC10.
const TONE = {
  invited: "wait",
  active: "ok",
  disabled: "bad",
  proposed: "wait",
  approved: "ok",
  rejected: "bad",
};

// The master data a CSV file imports, in the order they build on each other (REQ-GEN-11; the
// kinds the modules register, a test pins them, PC10).
const IMPORT_KINDS = ["programmes", "intakes", "sections", "teachers", "courses", "rooms", "slots"];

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

function roleName(value) {
  const role = ROLES.find((each) => each.value === value);
  return role ? role.name : value;
}

function personName(user) {
  return user.full_name || user.email;
}

// PRD CI-S8 success: "Access for <name> ends on <day month year>." The date is the API's
// own, already in the organisation's zone (TR-API-09), written with the month's name.
function accessWords(user) {
  if (!user.valid_until) return `${personName(user)} has no end date.`;
  const [year, month, day] = user.valid_until.slice(0, 10).split("-");
  const date = `${Number(day)} ${MONTHS[Number(month) - 1]} ${year}`;
  return `Access for ${personName(user)} ends on ${date}.`;
}

// The keys inside a rule's value, in words (browser run 3 C02); any other key reads as
// codeWords writes it.
const VALUE_WORDS = new Map([
  ["min_class_12_percent", "Minimum Class 12 percentage"],
  ["min_age_years", "Minimum age (years)"],
  ["max_age_years", "Maximum age (years)"],
]);

// A stored value in plain words (browser run 1 F11, run 3 C02): one "Name: value" line per
// key of an object, and a value without keys as one line. A value of just a start and an end
// (the quiet hours) is one line "From <start> to <end>". null is "not set"; a nested value
// stays JSON.
function plainLines(value) {
  if (value !== null && typeof value === "object" && !Array.isArray(value)) {
    const names = Object.keys(value);
    if (names.length === 2 && names.includes("start") && names.includes("end")) {
      return [`From ${value.start} to ${value.end}`];
    }
    return names.map((name) => `${valueName(name)}: ${plainValue(value[name])}`);
  }
  return [plainValue(value)];
}

function valueName(name) {
  return VALUE_WORDS.get(name) || codeWords(name);
}

function plainValue(value) {
  if (value === null) return "not set";
  if (typeof value === "object") return JSON.stringify(value);
  return String(value);
}

// A code the API stores, in words (B09): underscores and dots become spaces and the first
// letter a capital, so "timetable_version_created" reads "Timetable version created".
function codeWords(code) {
  const text = code.replaceAll("_", " ").replaceAll(".", " ");
  return text.charAt(0).toUpperCase() + text.slice(1);
}

// An audit row's changes in words (B09): one line per field. The audit stores each change
// as [old, new] (campus/core/audit.py), shown "Field: old to new"; any other value is shown
// as it is. An empty value is "(empty)".
function changeLines(changes) {
  return Object.entries(changes).map(([field, value]) => {
    if (Array.isArray(value) && value.length === 2) {
      return `${codeWords(field)}: ${changeValue(value[0])} to ${changeValue(value[1])}`;
    }
    return `${codeWords(field)}: ${changeValue(value)}`;
  });
}

function changeValue(value) {
  if (value === null || value === "" || (Array.isArray(value) && value.length === 0)) {
    return "(empty)";
  }
  if (Array.isArray(value)) return value.join(", "); // a list of names, such as roles
  if (typeof value === "object") return JSON.stringify(value);
  return String(value);
}

// A tab that shows one list of the API (PC9): its first page when the tab opens, and the
// next page under it with "Show more". Rows keep the API's order.
function listTab(path) {
  return {
    ...Campus.part(),
    items: [],
    next_cursor: null,

    init() {
      return Campus.fill(this, () => this.readPage({ page_size: PAGE_SIZE }));
    },

    more() {
      const params = { page_size: PAGE_SIZE, cursor: this.next_cursor };
      return Campus.fill(this, () => this.readPage(params));
    },

    async readPage(params) {
      const page = await Campus.api("GET", path + "?" + new URLSearchParams(params));
      this.items.push(...page.items);
      this.next_cursor = page.next_cursor;
      return this.items.length > 0;
    },
  };
}

document.addEventListener("alpine:init", () => {
  Alpine.data("systemAdminAdministration", () => ({
    ...Campus.part(),
    tabs: [], // the tabs this person's permissions open
    tab: "", // the open tab

    init() {
      return Campus.fill(this, async () => {
        const permissions = (await Campus.currentUser()).permissions;
        this.tabs = TABS.filter((tab) => tab.needs.some((key) => key in permissions));
        const history = this.tabs.some((tab) => tab.key === "history");
        // Another page links to one record's history with ?record= (OQ-5 A).
        this.tab = history && Campus.query("record") ? "history" : this.tabs[0]?.key || "";
        return this.tabs.length > 0;
      });
    },
  }));

  // Users: the list (S8-1), Invite (REQ-GEN-15, D-53) and the changes of W-24.
  Alpine.data("adminUsers", () => ({
    ...Campus.part(),
    roleChoices: ROLES,
    statusChoices: USER_STATUSES,
    words: codeWords, // a user's status (B15)
    status: "", // the filters ("" is all)
    role: "",
    q: "",
    items: [],
    next_cursor: null,
    invite: {
      ...Campus.form(),
      email: "",
      full_name: "",
      roles: [],
      password: "",
      valid_until: "",
      department: "",
    },
    selected: null, // the user the change form is for
    change: { ...Campus.form(), roles: [], department: "", valid_until: "" },

    init() {
      return this.search();
    },

    params() {
      const params = { page_size: PAGE_SIZE };
      if (this.status) params.status = this.status;
      if (this.role) params.role = this.role;
      if (this.q) params.q = this.q;
      return params;
    },

    search() {
      return Campus.fill(this, async () => {
        const query = new URLSearchParams(this.params());
        const page = await Campus.api("GET", "/admin/users?" + query);
        this.items = page.items;
        this.next_cursor = page.next_cursor;
        return page.items.length > 0;
      });
    },

    // "Show more": the next page, added below (PC9).
    more() {
      return Campus.fill(this, async () => {
        const params = { ...this.params(), cursor: this.next_cursor };
        const page = await Campus.api("GET", "/admin/users?" + new URLSearchParams(params));
        this.items.push(...page.items);
        this.next_cursor = page.next_cursor;
        return true;
      });
    },

    roleNames(user) {
      return user.roles.map(roleName).join(", ");
    },

    // A user's status as a colour word: the status only picks a key of the page's own table.
    tone(user) {
      return Object.hasOwn(TONE, user.status) ? TONE[user.status] : "";
    },

    // The user's own history on the History tab (OQ-5 A, PC4).
    historyLink(user) {
      return Campus.link(THIS_PAGE, { record: user.id });
    },

    shortTime(text) {
      return Campus.shortTime(text);
    },

    // Invite: the person types the first password (no invitation email: L-06, L-10). An end
    // date or a department is sent only when typed.
    sendInvite() {
      const form = this.invite;
      return Campus.send(form, async () => {
        const body = {
          email: form.email,
          full_name: form.full_name,
          roles: form.roles,
          password: form.password,
        };
        if (form.valid_until) body.valid_until = Campus.withOffset(form.valid_until);
        if (form.department) body.department = form.department;
        const user = await Campus.api("POST", "/admin/users", { json: body });
        Object.assign(form, { email: "", full_name: "", roles: [], password: "" });
        Object.assign(form, { valid_until: "", department: "" });
        await this.search();
        return accessWords(user);
      });
    },

    // The panel sits under the whole list, so once Alpine has drawn it the page scrolls to it
    // and its first control takes the focus (browser run 1 F08).
    choose(user) {
      this.selected = user;
      Object.assign(this.change, { error: "", done: "", valid_until: "" });
      this.change.roles = [...user.roles];
      this.change.department = user.department ?? "";
      this.$nextTick(() => {
        this.$refs.changePanel.scrollIntoView();
        this.$refs.changePanel.querySelector("input").focus();
      });
    },

    // One change of W-24, sent with the version the page loaded (TR-API-03). The row then
    // shows the API's answer. After 409 VERSION_CHANGED the list is read again, so the next
    // try sends the new version.
    patch(fields, words) {
      const user = this.selected;
      return Campus.send(this.change, async () => {
        try {
          const path = "/admin/users/" + encodeURIComponent(user.id);
          const changed = await Campus.api("PATCH", path, { json: fields, ifMatch: user.version });
          Object.assign(user, changed);
          return words(changed);
        } catch (error) {
          if (error.code === "VERSION_CHANGED") await this.readAgain(user.id);
          throw error;
        }
      });
    },

    async readAgain(id) {
      await this.search();
      this.selected = this.items.find((each) => each.id === id) ?? null;
    },

    changeRoles() {
      const words = (user) => `${personName(user)} now has the roles ${this.roleNames(user)}.`;
      return this.patch({ roles: this.change.roles }, words);
    },

    saveDepartment() {
      const words = (user) =>
        user.department
          ? `${personName(user)} is in ${user.department}.`
          : `${personName(user)} has no department.`;
      return this.patch({ department: this.change.department }, words);
    },

    setEnd() {
      return this.patch({ valid_until: Campus.withOffset(this.change.valid_until) }, accessWords);
    },

    removeEnd() {
      return this.patch({ valid_until: null }, accessWords);
    },

    // PC1 (b): Enable for a disabled user, Disable for any other.
    statusAction() {
      return this.selected.status === "disabled" ? "Enable" : "Disable";
    },

    switchStatus() {
      const status = this.selected.status === "disabled" ? "active" : "disabled";
      return this.patch({ status }, (user) => `${personName(user)} is ${user.status}.`);
    },
  }));

  // Programmes, their intakes and sections (S8-9), and for the system administrator the CSV
  // import (REQ-GEN-11): its columns (S8-12) and its job (PC5). No form changes these lists.
  Alpine.data("adminProgrammes", () => ({
    ...Campus.part(),
    items: [],
    next_cursor: null,
    sections: { ...Campus.part(), intake: null, items: [], next_cursor: null },
    canImport: false, // /me holds master_data.import (PC1)
    kinds: IMPORT_KINDS,
    kind: "",
    columns: null, // the column names of the chosen kind, from the API
    columnsError: "",
    importing: Campus.form(),
    jobId: "",
    job: null, // the last read of GET /jobs/{id}
    note: "", // Campus.watchJob's note: why the person still waits

    init() {
      return Campus.fill(this, async () => {
        this.canImport = "master_data.import" in (await Campus.currentUser()).permissions;
        return this.readPage({ page_size: PAGE_SIZE });
      });
    },

    async readPage(params) {
      const page = await Campus.api("GET", "/programmes?" + new URLSearchParams(params));
      this.items.push(...page.items);
      this.next_cursor = page.next_cursor;
      return this.items.length > 0;
    },

    // "Show more": the next page, added below (PC9).
    more() {
      return Campus.fill(this, () =>
        this.readPage({ page_size: PAGE_SIZE, cursor: this.next_cursor }),
      );
    },

    // D-53: a programme's department is an optional label; none is shown as "—" (B10).
    departmentName(programme) {
      return programme.department || "—";
    },

    showSections(intake) {
      this.sections.intake = intake;
      this.sections.items = [];
      return this.readSections({ intake_id: intake.id, page_size: PAGE_SIZE });
    },

    moreSections() {
      const params = { intake_id: this.sections.intake.id, page_size: PAGE_SIZE };
      return this.readSections({ ...params, cursor: this.sections.next_cursor });
    },

    readSections(params) {
      return Campus.fill(this.sections, async () => {
        const page = await Campus.api("GET", "/sections?" + new URLSearchParams(params));
        this.sections.items.push(...page.items);
        this.sections.next_cursor = page.next_cursor;
        return this.sections.items.length > 0;
      });
    },

    // The columns of the chosen kind; "Choose" (no kind) reads nothing.
    async readColumns() {
      this.columns = null;
      this.columnsError = "";
      if (!this.kind) return;
      try {
        const path = `/admin/imports/${encodeURIComponent(this.kind)}/columns`;
        this.columns = (await Campus.api("GET", path)).columns;
      } catch (error) {
        this.columnsError = Campus.describe(error);
      }
    },

    columnsText() {
      if (this.columns === null) return "";
      if (this.columns.length === 0) return "The column list is not available yet.";
      return "Columns, in this order: " + this.columns.join(", ");
    },

    // Send the chosen file; the import runs as a job, watched until done or failed (PC5).
    async upload(formElement) {
      this.job = null;
      this.note = "";
      await Campus.send(this.importing, async () => {
        const path = "/admin/imports/" + encodeURIComponent(this.kind);
        this.jobId = (await Campus.api("POST", path, { form: new FormData(formElement) })).job_id;
        return "";
      });
      if (this.importing.error) return;
      try {
        await Campus.watchJob(this.jobId, (job, note) => {
          this.job = job;
          this.note = note;
        });
      } catch (error) {
        this.importing.error = Campus.describe(error);
      }
    },

    // "Check again": one more read of the job (PC5).
    checkAgain() {
      return Campus.send(this.importing, async () => {
        this.job = await Campus.api("GET", "/jobs/" + encodeURIComponent(this.jobId));
        this.note = "";
        return "";
      });
    },

    // The job as the API gives it: its status, its progress, or how many rows it imported.
    jobWords() {
      const job = this.job;
      if (job === null) return "";
      if (job.status === "failed") return `The import failed: ${job.error}`;
      if (job.status === "done" && job.result) {
        const rows = Campus.count(job.result.rows, "row", "rows");
        return `Imported ${job.result.imported} of ${rows}.`;
      }
      if (job.status === "done") return "The import is done.";
      if (job.progress) {
        const rows = Campus.count(job.progress.total, "row", "rows");
        return `Importing: ${job.progress.done} of ${rows}.`;
      }
      return "The import is waiting in the queue.";
    },

    // The rows' problems; REQ-GEN-11: a file with any problem imports nothing.
    problems() {
      return (this.job && this.job.result && this.job.result.problems) || [];
    },
  }));

  // Fee structures: the approved ones only (W-07, D-49); they change through finance.
  Alpine.data("adminFeeStructures", () => ({
    ...listTab("/fee-structures"),

    total(row) {
      return Campus.rupees(row.total); // PC2
    },

    // The scholarship's code in words, with its percent (browser run 3 C02).
    scholarship(row) {
      if (!row.scholarship_code) return "None";
      return `${codeWords(row.scholarship_code)}, ${row.scholarship_percent}%`;
    },

    shares(row) {
      return row.instalment_shares.map((share) => `${share}%`).join(", ");
    },

    dueDates(row) {
      return row.later_due_dates.join(", ");
    },
  }));

  // Rules: the policy settings, read only (W-20, D-56): the value in use and any newer
  // proposed or rejected revision of the same key.
  Alpine.data("adminRules", () => ({
    ...listTab("/settings"),
    words: codeWords, // each rule's key and status (B09)

    valueLines(row) {
      return plainLines(row.value);
    },

    // A rule's status as a colour word: the status only picks a key of the page's own table.
    tone(row) {
      return Object.hasOwn(TONE, row.status) ? TONE[row.status] : "";
    },

    shortTime(text) {
      return Campus.shortTime(text);
    },
  }));

  // History: the events of one record (REQ-GEN-05; GET /audit-events needs the record), with
  // the filters person, office and period (W-17, S8-4), and the export (REQ-GEN-10, W-19).
  Alpine.data("adminHistory", () => ({
    ...Campus.part(),
    state: "ready", // nothing is read until a record is chosen
    searched: false,
    officeChoices: ROLES,
    record: "",
    actor: "", // a person's user id
    office: "", // a role name (W-17, L-25: the person's role today)
    from: "", // datetime-local values (PC3)
    to: "",
    items: [],
    next_cursor: null,
    limited: false, // the API hides some rows' content from this reader (L-18)
    canExport: false, // /me holds export (W-18)
    exporting: { ...Campus.form(), purpose: "" },
    words: codeWords, // each row's action and record (B09)

    async init() {
      try {
        const permissions = (await Campus.currentUser()).permissions;
        this.limited = !(permissions["audit.read"] || []).includes("all");
        this.canExport = "export" in permissions;
      } catch (error) {
        this.state = "error";
        this.error = Campus.describe(error);
        return;
      }
      this.record = Campus.query("record"); // another page linked here (OQ-5 A)
      if (this.record) await this.search();
    },

    // The filters the person typed; an empty one is left out.
    filters() {
      const filters = {};
      if (this.record.trim()) filters.record = this.record.trim();
      if (this.actor.trim()) filters.actor = this.actor.trim();
      if (this.office) filters.office = this.office;
      if (this.from) filters.occurred_from = Campus.withOffset(this.from);
      if (this.to) filters.occurred_to = Campus.withOffset(this.to);
      return filters;
    },

    search() {
      this.searched = true;
      this.items = [];
      return Campus.fill(this, () => this.readPage({ ...this.filters(), page_size: PAGE_SIZE }));
    },

    // "Show more": the next page, added below (PC9).
    more() {
      const params = { ...this.filters(), page_size: PAGE_SIZE, cursor: this.next_cursor };
      return Campus.fill(this, () => this.readPage(params));
    },

    async readPage(params) {
      const page = await Campus.api("GET", "/audit-events?" + new URLSearchParams(params));
      this.items.push(...page.items);
      this.next_cursor = page.next_cursor;
      return this.items.length > 0;
    },

    shortTime(text) {
      return Campus.shortTime(text);
    },

    // Who acted: the person's name, or the kind of actor (a job or the AI has no name, R34).
    who(event) {
      return event.actor_name || event.actor_type;
    },

    // What changed, one line per changed field. OQ-6 A: for a reader the API limits, a row
    // with neither changes nor a reason is one whose content it did not show.
    changesLines(event) {
      if (event.changes !== null) return changeLines(event.changes);
      return this.limited && event.reason === null ? ["Not shown to your role."] : [];
    },

    // Export history: the same filters and a purpose (REQ-GEN-10). The API refuses an
    // export above its row limit with the PRD's sentence (W-19).
    exportHistory() {
      return Campus.send(this.exporting, async () => {
        const body = { ...this.filters(), purpose: this.exporting.purpose };
        const file = await Campus.download("POST", "/audit-events/export", { json: body });
        return `Saved ${file}.`;
      });
    },
  }));

  // A part of a tab, for the states.html include inside it: x-data="adminPart(sections)"
  // makes that part's state and error the ones the include shows.
  Alpine.data("adminPart", (part) => part);
});
