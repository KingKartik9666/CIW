// "Admissions board" for the admissions officer and the registrar (REQ-GEN-14; PRD screen
// CI-S9; decision note 013 W-01 to W-04). One column per stage, each read from the API
// (GET /applications?stage=, D-44); a card shows the name, the days waiting and the officer's
// next action (D-46). The officer assigns an owner (W-03) and records a reminder (REQ-ADM-22,
// D-47), and records an enquiry and makes an application from it (pg-rulings OQ9 B). The API
// decides each stage, line, refusal and duplicate warning; the page shows them (PC1).
"use strict";

// The API's stages (D-44; a test pins them to Stage in campus/admissions/domain.py, PC10),
// with the PRD's column titles (CI-M1 J). "closed" is a filter choice only (pg-rulings OQ12).
const BOARD_COLUMNS = ["new", "documents", "review", "offered", "enrolled"];
const STAGE_TITLES = {
  new: "New",
  documents: "Documents",
  review: "Review",
  offered: "Offered",
  enrolled: "Enrolled",
  closed: "Closed",
};
const APPLICATION_PAGE = "/app/admissions-officer/application"; // CI-S2, ?no=<number>

// The API's enquiry sources (a test pins them to EnquiryIn, PC10), with REQ-ADM-01's words.
const ENQUIRY_SOURCES = [
  ["form", "Form"],
  ["phone", "Phone call"],
  ["walk_in", "Walk-in"],
];

// A date input's value as the API takes it: the typed YYYY-MM-DD, or null when left empty.
function dateOrNull(text) {
  return text === "" ? null : text;
}

// A presence check only, as on CI-S2's Approve offer (browser run 2 B03): the words of the
// fields still empty, from [[value, words], ...], or "" when all are filled in. The API
// checks everything else.
function stillToFill(fields) {
  const missing = fields.filter(([value]) => value === "").map(([, words]) => words);
  return missing.length > 0 ? `Still to fill in: ${missing.join(", ")}.` : "";
}

// One possible duplicate the API found (REQ-ADM-01): the application number when it gives
// one, then the matches it reports.
function duplicateLine(warning) {
  const matches = [];
  if (warning.same_mobile) matches.push("same mobile");
  if (warning.same_name_and_date_of_birth) matches.push("same name and date of birth");
  if (warning.exact_repeat) matches.push("exact repeat");
  const record = warning.application_no
    ? `application ${warning.application_no}`
    : warning.record_type;
  return `Possible duplicate (${record}): ${matches.join(", ")}.`;
}

document.addEventListener("alpine:init", () => {
  Alpine.data("admissionsOfficerBoard", () => ({
    ...Campus.part(),
    permissions: {}, // GET /me: {capability: [scopes]}; it shows or hides controls (PC1)
    assignees: [], // the active admissions officers (W-03), for the owner filter and Assign
    counts: null, // every application at each stage, whatever the filters (D-44, R23)
    stageChoices: Object.entries(STAGE_TITLES), // [stage, title] for the stage filter
    stage: "", // the filters the person sets: "" is every column
    owner: "", // "", "me" or an officer's id
    days: "", // waiting more than this many days, as typed
    applied: { owner: "", days: "" }, // the filters the columns were drawn with
    columns: [], // the stages shown
    round: 0, // each Apply draws the columns again, and each column reads its first page
    rereadError: "", // the words of a refused re-read after a create

    init() {
      return Campus.fill(this, async () => {
        this.permissions = (await Campus.currentUser()).permissions;
        this.assignees = (await Campus.api("GET", "/applications/assignees?page_size=100")).items;
        this.counts = await Campus.api("GET", "/applications/counts");
        this.apply();
        return true;
      });
    },

    can(capability) {
      return capability in this.permissions;
    },

    chooseOwner(owner) {
      this.owner = owner;
    },

    apply() {
      this.applied = { owner: this.owner, days: this.days };
      this.columns = this.stage === "" ? BOARD_COLUMNS : [this.stage];
      this.round += 1;
    },

    // After a create on this page (the "application-created" event): the counts again, and
    // each column its first page with the filters last applied. A refused read leaves the
    // board as it was drawn and shows the API's words above it.
    async reread() {
      this.rereadError = "";
      try {
        this.counts = await Campus.api("GET", "/applications/counts");
        this.round += 1;
      } catch (error) {
        this.rereadError = Campus.describe(error);
      }
    },
  }));

  // One column of the board. Its names differ from the board's (stage, owner, ...), because
  // in the page a column also sees the board's data.
  Alpine.data("boardColumn", () => ({
    ...Campus.part(),
    column: "", // this column's stage
    params: {}, // the list's query: stage, page size, then the filters that are set
    items: [], // the cards, in the API's order (PC9)
    cursor: null, // next_cursor: more cards to read
    moreError: "",

    start(stage, filters) {
      this.column = stage;
      this.params = { stage, page_size: "100" };
      if (filters.owner) this.params.owner = filters.owner;
      if (filters.days !== "") this.params.waiting_days_gt = filters.days;
      return this.load();
    },

    // The first page; again after an assignment or a reminder on one of its cards.
    load() {
      return Campus.fill(this, async () => {
        const page = await Campus.api("GET", "/applications?" + new URLSearchParams(this.params));
        this.items = page.items;
        this.cursor = page.next_cursor;
        return this.items.length > 0;
      });
    },

    async more() {
      this.moreError = "";
      try {
        const query = new URLSearchParams({ ...this.params, cursor: this.cursor });
        const page = await Campus.api("GET", "/applications?" + query);
        this.items = this.items.concat(page.items);
        this.cursor = page.next_cursor;
      } catch (error) {
        this.moreError = Campus.describe(error);
      }
    },

    title() {
      return STAGE_TITLES[this.column];
    },

    countLine(counts) {
      return `All applications at this stage: ${counts[this.column]}`;
    },

    waiting(item) {
      return `Waiting ${Campus.count(item.waiting_days, "day", "days")}`;
    },

    // The officer's line (D-46), never the applicant's `next_action` (note 013 W-02).
    nextAction(item) {
      return item.officer_next_action ?? "";
    },

    ownerLine(item) {
      return item.owner_name ? `Assigned to ${item.owner_name}` : "";
    },

    reminderLine(item) {
      const date = Campus.shortTime(item.last_reminder_at).slice(0, 10);
      return date ? `Last reminder ${date}` : "";
    },

    openLink(item) {
      return Campus.link(APPLICATION_PAGE, { no: item.application_no });
    },

    // No Remind in the Enrolled column: REQ-ADM-22 has no reminder once enrolled, and the
    // columns are fixed stages (K-41, D-44). The API refuses any reminder it does not allow.
    showsRemind() {
      return this.column !== "enrolled";
    },
  }));

  // Assign (W-03): opening the form reads the application, so the change carries the version
  // the officer saw (If-Match, TR-API-03); each answer gives the version for the next Assign
  // from the same open form. The API refuses anyone but an admissions officer.
  Alpine.data("assignForm", () => ({
    ...Campus.form(),
    version: null,
    officer: null, // the chosen {id, full_name} of the assignee list

    opened(isOpen, item) {
      if (!isOpen) return;
      return Campus.send(this, async () => {
        const path = "/applications/" + encodeURIComponent(item.application_no);
        this.version = (await Campus.api("GET", path)).version;
        return "";
      });
    },

    choose(officer) {
      this.officer = officer;
    },

    submit(item) {
      return Campus.send(this, async () => {
        const path = "/applications/" + encodeURIComponent(item.application_no);
        const json = { owner_id: this.officer ? this.officer.id : null };
        const changed = await Campus.api("PATCH", path, { json, ifMatch: this.version });
        this.version = changed.version;
        this.$dispatch("application-changed");
        return `Assigned to ${this.officer.full_name}.`;
      });
    },
  }));

  // Remind (REQ-ADM-22, D-47): the API records the date and the note, and sends nothing.
  Alpine.data("remindForm", () => ({
    ...Campus.form(),
    note: "",

    submit(item) {
      return Campus.send(this, async () => {
        const path = `/applications/${encodeURIComponent(item.application_no)}/reminders`;
        await Campus.api("POST", path, { json: { note: this.note } });
        this.note = "";
        this.$dispatch("application-changed");
        return "Reminder recorded. No message was sent; the applicant sees the date on their page.";
      });
    },
  }));

  // New enquiry (REQ-ADM-01, REQ-ADM-02): the route takes no Idempotency-Key.
  Alpine.data("newEnquiryForm", () => ({
    ...Campus.form(),
    sources: ENQUIRY_SOURCES,
    source: "", // the chosen index in ENQUIRY_SOURCES, "" before a choice
    fullName: "",
    mobile: "",
    dateOfBirth: "",
    nextContactDate: "",
    warnings: [], // the last answer's duplicate warnings, as lines

    // The fields EnquiryIn requires; the two dates may stay empty.
    async submit() {
      const missing = stillToFill([
        [this.source, "source"],
        [this.fullName, "full name"],
        [this.mobile, "mobile"],
      ]);
      if (missing) {
        this.done = "";
        this.error = missing;
        return;
      }
      return Campus.send(this, async () => {
        this.warnings = [];
        const json = {
          source: ENQUIRY_SOURCES[this.source][0],
          full_name: this.fullName,
          mobile: this.mobile,
          date_of_birth: dateOrNull(this.dateOfBirth),
          next_contact_date: dateOrNull(this.nextContactDate),
        };
        const created = await Campus.api("POST", "/enquiries", { json });
        this.warnings = created.warnings.map(duplicateLine);
        // Saved: an empty form, so a second press sends nothing (browser run 2 B04). A
        // refusal leaves this line unreached and keeps what was typed.
        this.source = "";
        this.fullName = "";
        this.mobile = "";
        this.dateOfBirth = "";
        this.nextContactDate = "";
        return "Enquiry saved.";
      });
    },
  }));

  // Create application (REQ-GEN-03, L-10). Opening the form reads the enquiries (oldest
  // first, PC9) and the programmes with their intakes. A choice is a list index, never an
  // API id in the page; the ids go only in the request. One Idempotency-Key per create
  // (REQ-GEN-09, TR-API-04): kept on a retry after a refusal, a new one after a 201.
  Alpine.data("newApplicationForm", () => ({
    ...Campus.form(),
    enquiries: [],
    enquiryCursor: null, // next_cursor of the enquiry list: Show more
    programmes: [],
    enquiry: "", // the chosen index in each list, "" before a choice
    programme: "",
    intake: "",
    // The docs/02 §4.1 fields with the API's names, as typed.
    fields: {
      full_name: "",
      date_of_birth: "",
      mobile: "",
      mobile_code: "",
      email: "",
      address: "",
      pin_code: "",
      class_12_percent: "",
      guardian_name: "",
      guardian_relation: "",
      guardian_email: "",
      guardian_mobile: "",
      password: "",
    },
    key: "",
    createdNo: "", // the application number of the last 201, for the Open link
    warnings: [], // the last answer's duplicate warnings, as lines

    opened(isOpen) {
      if (!isOpen) return;
      return Campus.send(this, async () => {
        const page = await Campus.api("GET", "/enquiries?page_size=100");
        this.enquiries = page.items;
        this.enquiry = ""; // a new list: an old index could name another enquiry, or none
        this.enquiryCursor = page.next_cursor;
        this.programmes = (await Campus.api("GET", "/programmes?page_size=100")).items;
        return "";
      });
    },

    moreEnquiries() {
      return Campus.send(this, async () => {
        const query = new URLSearchParams({ page_size: "100", cursor: this.enquiryCursor });
        const page = await Campus.api("GET", "/enquiries?" + query);
        this.enquiries = this.enquiries.concat(page.items);
        this.enquiryCursor = page.next_cursor;
        return "";
      });
    },

    // The enquiry's name, mobile and date of birth are starting values the officer can change.
    chooseEnquiry(index) {
      this.enquiry = index;
      const chosen = this.enquiries[index];
      this.fields.full_name = chosen.full_name;
      this.fields.mobile = chosen.mobile;
      this.fields.date_of_birth = chosen.date_of_birth ?? "";
    },

    chooseProgramme(index) {
      this.programme = index;
      this.intake = "";
    },

    chooseIntake(index) {
      this.intake = index;
    },

    // The chosen programme's intakes, as the API gives them: a closed one is shown, marked.
    intakes() {
      return this.programme === "" ? [] : this.programmes[this.programme].intakes;
    },

    enquiryLabel(enquiry) {
      return `${enquiry.full_name}, ${enquiry.mobile}`;
    },

    programmeLabel(programme) {
      return `${programme.code}: ${programme.name}`;
    },

    intakeLabel(intake) {
      return intake.is_open ? intake.label : `${intake.label} (closed)`;
    },

    // The fields ApplicationIn requires, in the form's order; the mobile code and the
    // guardian may stay empty.
    async submit() {
      const fields = this.fields;
      const missing = stillToFill([
        [this.enquiry, "enquiry"],
        [fields.full_name, "full name"],
        [fields.date_of_birth, "date of birth"],
        [fields.mobile, "mobile"],
        [fields.email, "email"],
        [fields.address, "address"],
        [fields.pin_code, "PIN code"],
        [this.programme, "programme"],
        [this.intake, "intake"],
        [fields.class_12_percent, "Class 12 percentage"],
        [fields.password, "initial password"],
      ]);
      if (missing) {
        this.done = "";
        this.error = missing;
        return;
      }
      return Campus.send(this, async () => {
        this.createdNo = "";
        this.warnings = [];
        this.key = this.key || Campus.newKey();
        const json = {
          enquiry_id: this.enquiries[this.enquiry].id,
          programme_id: this.programmes[this.programme].id,
          intake_id: this.intakes()[this.intake].id,
          ...this.fields,
        };
        const created = await Campus.api("POST", "/applications", {
          json,
          idempotencyKey: this.key,
        });
        this.key = ""; // the next create is a new action
        this.fields.password = "";
        this.createdNo = created.application.application_no;
        this.warnings = created.warnings.map(duplicateLine);
        this.$dispatch("application-created"); // the board reads itself again
        return `Application ${this.createdNo} created.`;
      });
    },

    openLink() {
      return this.createdNo ? Campus.link(APPLICATION_PAGE, { no: this.createdNo }) : "";
    },
  }));
});
