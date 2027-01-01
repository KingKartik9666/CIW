// Campus Intelligence website: the only file that calls the API (campus/web/CLAUDE.md).
// Every page loads it first, then its screen's own file, then Alpine.js (all deferred).
// Values from the API are shown with x-text only, never as HTML.
"use strict";

const Campus = (() => {
  const API = "/api/v1";
  const HOME_PAGE = "/app/";
  const SIGN_IN_PAGE = "/app/login";
  const UNSAFE_METHODS = ["POST", "PUT", "PATCH", "DELETE"];

  // Django's CSRF cookie (TR-SEC-05). Read again for every call: signing in changes it.
  function csrfToken() {
    const cookie = document.cookie.split("; ").find((part) => part.startsWith("csrftoken="));
    return cookie ? cookie.slice("csrftoken=".length) : "";
  }

  // A refusal from the API, read from its error body (TR-API-06):
  // {"error": {"code", "message", "fields": [{"name", "problem"}], "request_id"}}.
  // `retryAfter` is the number of seconds a 429 asks the person to wait (TR-API-10).
  class ApiError extends Error {
    constructor(status, body, retryAfter) {
      const error = (body && body.error) || {};
      super(error.message || "Something went wrong. Please try again.");
      this.status = status;
      this.code = error.code || "";
      this.fields = error.fields || [];
      this.requestId = error.request_id || "";
      this.retryAfter = retryAfter;
    }
  }

  // The website's one call to the API. api() and download() below send it and read the
  // answer each in their own way. Options:
  //   json            a body sent as JSON
  //   form            a FormData body, for file uploads (the browser sets the multipart type)
  //   idempotencyKey  for routes that take one (TR-API-04): make it with newKey() once per
  //                   action of the person, and send the same key again when retrying it
  //   ifMatch         the version the screen loaded (TR-API-03)
  // Returns the answer when the API accepted the call, or throws an ApiError. A 401 on any
  // call but sign-in means there is no session, so the browser goes to the sign-in page.
  async function request(method, path, options) {
    const headers = { Accept: "application/json" };
    let body;
    if (UNSAFE_METHODS.includes(method)) headers["X-CSRFToken"] = csrfToken();
    if (options.json !== undefined) {
      headers["Content-Type"] = "application/json";
      body = JSON.stringify(options.json);
    } else if (options.form !== undefined) {
      body = options.form;
    }
    if (options.idempotencyKey) headers["Idempotency-Key"] = options.idempotencyKey;
    if (options.ifMatch !== undefined) headers["If-Match"] = String(options.ifMatch);

    let response;
    try {
      response = await fetch(API + path, { method, headers, body, credentials: "same-origin" });
    } catch {
      const message = "The server cannot be reached. Please try again.";
      throw new ApiError(0, { error: { message } }, null);
    }
    if (response.status === 401 && path !== "/auth/login") window.location.assign(SIGN_IN_PAGE);
    if (!response.ok) {
      const data = await response.json().catch(() => null);
      const retryAfter = Number(response.headers.get("Retry-After")) || null;
      throw new ApiError(response.status, data, retryAfter);
    }
    return response;
  }

  // A call answered with JSON: api("GET", "/me"), api("POST", "/x", {json: {...}}).
  // Returns the body (null for 204) or throws an ApiError.
  async function api(method, path, options = {}) {
    const response = await request(method, path, options);
    return response.status === 204 ? null : await response.json().catch(() => null);
  }

  // A call answered with a file to save, such as the audit export (a CSV). The browser saves
  // it under the name in the answer's Content-Disposition, or "download.csv", through a
  // temporary <a download> link to the answer's bytes. Returns the file name, or throws an
  // ApiError as api() does.
  async function download(method, path, options = {}) {
    const response = await request(method, path, options);
    const named = /filename="([^"]+)"/.exec(response.headers.get("Content-Disposition") || "");
    const name = named ? named[1] : "download.csv";
    const url = URL.createObjectURL(await response.blob());
    const link = document.createElement("a");
    link.href = url;
    link.download = name;
    document.body.append(link);
    link.click();
    link.remove();
    URL.revokeObjectURL(url);
    return name;
  }

  // A new Idempotency-Key for one action of the person (TR-API-04).
  function newKey() {
    return crypto.randomUUID();
  }

  // The words a person sees for a failed call: the API's message, each field's problem, how
  // long to wait after a 429, and the code and request id to quote when reporting it. A
  // problem gets a full stop unless it already ends a sentence. A field whose problem is the
  // message again is not said twice (browser run 5, D06); when no other field is left, the
  // message is written as a sentence.
  function describe(error) {
    if (!(error instanceof ApiError)) {
      console.error(error);
      return "Something went wrong. Please try again.";
    }
    const sentence = (text) => text + (/[.!?]$/.test(text) ? "" : ".");
    // Compared without end spaces, one final full stop or the case of the first letter.
    const plain = (text) => {
      const words = text.trim().replace(/\.$/, "");
      return words.charAt(0).toLowerCase() + words.slice(1);
    };
    const fields = error.fields.filter((field) => plain(field.problem) !== plain(error.message));
    const alone = fields.length === 0 && error.fields.length > 0;
    const message = error.message.charAt(0).toUpperCase() + error.message.slice(1);
    const parts = [alone ? sentence(message) : error.message];
    for (const field of fields) parts.push(`${field.name}: ${sentence(field.problem)}`);
    if (error.retryAfter) parts.push(`Please wait ${count(error.retryAfter, "second", "seconds")} and try again.`);
    if (error.code) parts.push(`(${error.code}${error.requestId ? ", request " + error.requestId : ""})`);
    return parts.join(" ");
  }

  // States. Each part of a screen is "loading", "empty", "error" or "ready" (PRD 18.1).
  // Put ...Campus.part() in the part's x-data, include templates/web/states.html, and load
  // with Campus.fill(this, async () => { ...; return true when there is something to show }).
  function part() {
    return { state: "loading", error: "" };
  }

  async function fill(target, load) {
    target.state = "loading";
    target.error = "";
    try {
      target.state = (await load()) ? "ready" : "empty";
    } catch (error) {
      target.state = "error";
      target.error = describe(error);
    }
  }

  // A form that changes something: put ...Campus.form() in its own x-data and send with
  // Campus.send(this, async () => { ...; return "the success message" }).
  function form() {
    return { sending: false, error: "", done: "" };
  }

  async function send(target, action) {
    target.sending = true;
    target.error = "";
    target.done = "";
    try {
      target.done = await action();
    } catch (error) {
      target.error = describe(error);
    } finally {
      target.sending = false;
    }
  }

  // Wait `ms` milliseconds: await Campus.wait(2000).
  function wait(ms) {
    return new Promise((resolve) => setTimeout(resolve, ms));
  }

  // Long work runs as a job (TR-API-05). watchJob reads GET /jobs/{id} every 2 seconds until
  // the job is done or failed, at most 150 times (5 minutes), and gives each read to
  // onChange(job, note). The note tells the person why they still wait. The page's "Check
  // again" button reads the job once more with Campus.api. A refused read rejects.
  const JOB_READ_EVERY_MS = 2000;
  const JOB_MOST_READS = 150;
  const JOB_QUIET_READS = 10; // reads with no sign of the worker before the note says so

  async function watchJob(id, onChange) {
    let quiet = 0; // reads in a row that found the job queued with no progress
    for (let reads = 1; ; reads += 1) {
      const job = await api("GET", "/jobs/" + encodeURIComponent(id));
      const over = job.status === "done" || job.status === "failed";
      quiet = job.status === "queued" && job.progress === null ? quiet + 1 : 0;
      let note = quiet >= JOB_QUIET_READS ? "Waiting for the worker to start." : "";
      if (!over && reads === JOB_MOST_READS) {
        note = "Still working. Press Check again to read it later.";
      }
      onChange(job, note);
      if (over || reads === JOB_MOST_READS) return job;
      await wait(JOB_READ_EVERY_MS);
    }
  }

  // The signed-in person (GET /me), read once per page.
  let me = null;
  function currentUser() {
    me = me || api("GET", "/me");
    return me;
  }

  // A time from the API is already in the organisation's time zone, with its offset
  // (TR-API-09): "2027-01-04T09:30:00+05:30" is shown as "2027-01-04 09:30".
  function shortTime(text) {
    return text ? text.slice(0, 16).replace("T", " ") : "";
  }

  // A time the person typed in an <input type="datetime-local">, such as "2027-01-04T09:30",
  // with seconds and this browser's offset from UTC on that date: "2027-01-04T09:30:00+05:30".
  // Every time sent to the API carries an offset (TR-API-09).
  function withOffset(value) {
    if (!value) return "";
    const time = value.length === 16 ? value + ":00" : value; // the input leaves out ":00"
    const east = -new Date(time).getTimezoneOffset(); // minutes ahead of UTC (India: 330)
    const sign = east < 0 ? "-" : "+";
    const hours = String(Math.floor(Math.abs(east) / 60)).padStart(2, "0");
    const minutes = String(Math.abs(east) % 60).padStart(2, "0");
    return `${time}${sign}${hours}:${minutes}`;
  }

  // An amount from the API is a rupee string with two places (TR-DAT-02), for example
  // "1234567.50" or "-500.00". It is shown as "₹12,34,567.50" and "-₹500.00": the last three
  // digits, then pairs (Indian grouping). Text work only, so no amount is ever changed.
  function rupees(text) {
    if (!text) return "";
    const sign = text.startsWith("-") ? "-" : "";
    const [whole, paise] = text.slice(sign.length).split(".");
    let grouped = whole.slice(-3);
    let rest = whole.slice(0, -3);
    while (rest) {
      grouped = rest.slice(-2) + "," + grouped;
      rest = rest.slice(0, -2);
    }
    return `${sign}₹${grouped}.${paise}`;
  }

  // A count with its noun, singular for one only: count(1, "meeting", "meetings") is
  // "1 meeting"; count(0, ...) and count(2, ...) are "0 meetings" and "2 meetings".
  function count(n, one, many) {
    return `${n} ${n === 1 ? one : many}`;
  }

  // Links. A page address carries a record's key in its query string, for example
  // /app/staff/application?no=APP-2027-0001. link() is the only way a value from the API
  // reaches :href: the path is one the script names, under /app/, and the values are
  // URL-encoded, so a value can never make a link to another site or a javascript: link.
  function link(path, params) {
    if (typeof path !== "string" || !path.startsWith(HOME_PAGE)) return "";
    const search = new URLSearchParams(params).toString();
    return search ? `${path}?${search}` : path;
  }

  // The value of `name` in this page's address (link() wrote it), or "" when it is not there.
  function query(name) {
    return new URLSearchParams(window.location.search).get(name) ?? "";
  }

  // A file link the API gave (GET /api/v1/files/{token}, TR-SEC-06), or "" for anything
  // else, so :href never takes another kind of address from the API. The page shows it as
  // a download link, never as an image.
  const FILE_LINK = /^\/api\/v1\/files\/[A-Za-z0-9_.:-]+$/;
  function fileLink(url) {
    return typeof url === "string" && FILE_LINK.test(url) ? url : "";
  }

  // The screens each role finds on the home page, in this order. Only links: the API decides
  // what each person may do (REQ-GEN-03). Add a row when you add a screen; the page table in
  // tests/integration/web/test_scaffold.py has the same rows in the same order.
  const STAFF = [
    "admissions_officer",
    "registrar",
    "accounts_officer",
    "finance_head",
    "timetable_coordinator",
    "head_of_department",
    "teacher",
    "campus_admin",
    "placement_officer",
    "system_admin",
  ];
  const EVERYONE = [...STAFF, "student", "guardian", "applicant"];
  const NOTICE_SENDERS = [ // the roles that send notices (docs/02 §3)
    "admissions_officer",
    "registrar",
    "accounts_officer",
    "timetable_coordinator",
    "campus_admin",
    "placement_officer",
  ];
  const SCREENS = [
    { title: "My timetable", url: "/app/teacher/timetable", roles: ["teacher"] },
    { title: "Registrar's campus overview", url: "/app/registrar/overview", roles: ["registrar"] },
    {
      title: "Admissions board",
      url: "/app/admissions-officer/board",
      roles: ["admissions_officer", "registrar"],
    },
    // "Application and document check" has no row: the board and the overview open it.
    { title: "My application", url: "/app/applicant/application", roles: ["applicant"] },
    {
      title: "Payment matching",
      url: "/app/accounts-officer/payment-matching",
      roles: ["accounts_officer", "finance_head"],
    },
    {
      title: "Fee ledger",
      url: "/app/accounts-officer/fee-ledger",
      roles: ["accounts_officer", "finance_head"],
    },
    { title: "Finance approvals", url: "/app/finance-head/approvals", roles: ["finance_head"] },
    {
      title: "Timetable studio",
      url: "/app/timetable-coordinator/studio",
      roles: ["timetable_coordinator", "registrar", "head_of_department"],
    },
    {
      title: "Workload board",
      url: "/app/head-of-department/workload",
      roles: ["head_of_department"],
    },
    { title: "Guardian portal", url: "/app/guardian/portal", roles: ["guardian"] },
    { title: "Student portal", url: "/app/student/portal", roles: ["student"] },
    { title: "Staff notices", url: "/app/staff/notices", roles: NOTICE_SENDERS },
    {
      title: "Administration and audit history",
      url: "/app/system-admin/administration",
      roles: ["system_admin", "registrar"],
    },
    { title: "Policy answer", url: "/app/not-in-build/policy-answer", roles: EVERYONE },
    {
      title: "Room calendar and requests",
      url: "/app/not-in-build/room-calendar",
      roles: [...STAFF, "student"],
    },
    {
      title: "Opening and shortlist",
      url: "/app/not-in-build/opening-shortlist",
      roles: ["placement_officer"],
    },
  ];

  function screensFor(roles) {
    return SCREENS.filter((screen) => screen.roles.some((role) => roles.includes(role)));
  }

  return {
    HOME_PAGE,
    SIGN_IN_PAGE,
    ApiError,
    api,
    download,
    newKey,
    describe,
    part,
    fill,
    form,
    send,
    wait,
    watchJob,
    currentUser,
    shortTime,
    withOffset,
    rupees,
    count,
    link,
    query,
    fileLink,
    screensFor,
  };
})();

document.addEventListener("alpine:init", () => {
  // The header of every page but sign-in: the person's name and the sign-out button.
  // Reading /me also sends a page opened without a session to the sign-in page (401).
  Alpine.data("session", () => ({
    name: "",
    async init() {
      try {
        this.name = (await Campus.currentUser()).full_name;
      } catch {
        // The screen itself shows what went wrong.
      }
    },
    async signOut() {
      try {
        await Campus.api("POST", "/auth/logout");
        window.location.assign(Campus.SIGN_IN_PAGE);
      } catch (error) {
        window.alert(Campus.describe(error));
      }
    },
  }));

  // The sign-in form (TR-SEC-01, TR-SEC-02). Afterwards the home page lists the screens.
  Alpine.data("signIn", () => ({
    ...Campus.form(),
    submit(event) {
      const fields = Object.fromEntries(new FormData(event.target));
      return Campus.send(this, async () => {
        await Campus.api("POST", "/auth/login", { json: fields });
        window.location.assign(Campus.HOME_PAGE);
        return "Signed in.";
      });
    },
  }));

  // The home page: the screens the person's roles open.
  Alpine.data("home", () => ({
    ...Campus.part(),
    screens: [],
    init() {
      return Campus.fill(this, async () => {
        this.screens = Campus.screensFor((await Campus.currentUser()).roles);
        return this.screens.length > 0;
      });
    },
  }));
});
