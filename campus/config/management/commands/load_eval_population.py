"""manage.py load_eval_population <population.json> --out <ids.json>: the EC-13 applicants in
the demo organisation (gates addendum 24 K-9, addendum 25 K-16).

The population file is the one of evals/generators/README.md section 1. The command loads it
the way the module seeds load the docs/02 §13 rows: through the modules' services, in one
transaction, so a refusal anywhere leaves nothing. It is an evaluation seed: decision note
003's rule that only seeds set counters covers its APP counter (K-9). It adds no route.

1. Refuses before it loads anything: no folder for --out, no CAMPUS_DEMO_PASSWORD (K-16
   N2), a fee head outside HEAD_CODES (N4), money with more than two decimals, an unknown
   programme or scholarship, no demo organisation or seeded staff, a population number that
   exists, an APP counter at or past the first number, an approved fee structure with other
   heads.
2. Moves the demo clock to LOAD_CLOCK_START, before every reply date (N3).
3. Per programme and intake: the programme and intake (reused by code and label), the
   eligibility rule (DCA's, where the programme has none), a section of its own with a seat
   per applicant, and an approved fee structure (reused when its heads are the same).
4. Sets the APP counter so that the first create gives the first population number, then
   takes each applicant, in number order, along the path of K-16 B1: enquiry, application,
   the checklist uploads, submit, the verifications, the officer's recommendation and the
   registrar's offer. The number and the fee plan each one gets must be the population's.
5. Puts the APP counter and the clock back as they were, commits, and writes the ids file.
"""

import datetime as dt
import json
import time
import uuid
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from campus.accounts import seed as accounts_seed
from campus.accounts import selectors as account_selectors
from campus.admissions import seed as admissions_seed
from campus.admissions import selectors as admissions_selectors
from campus.admissions import services as admissions
from campus.config.management.commands.seed_demo import DEMO_ORG_ID
from campus.core import clock, money
from campus.core.approvals import decide_approval
from campus.core.errors import ApiError
from campus.core.models import Organization
from campus.core.settings_rows import SettingMissing, get_setting, propose_and_approve_setting
from campus.core.tenancy import org_transaction
from campus.finance import selectors as finance_selectors
from campus.finance import services as finance
from campus.finance.selectors import FeePlanView

FORMAT = "campus-eval-population"  # evals/generators/README.md section 1
IST = ZoneInfo("Asia/Kolkata")
# K-16 N3: story time for the load, before the first reply date of the README (2 November).
LOAD_CLOCK_START = dt.datetime(2026, 11, 1, 10, 0, tzinfo=IST)
REPLY_TIME = dt.time(18, 0)  # the reply hour of the admissions seed's offers (L54(d))
SECTION_NAME = "Evaluation EC-13"  # never the story's Section A or B
BANK_ACCOUNT = "eval-fee-account"  # the account the statement meta names (README section 2)
# K-16 N4: the population's head names and the admissions seed's codes (FEE_HEADS).
HEAD_CODES = {
    "Tuition": ("tuition", False),
    "Laboratory": ("laboratory", False),
    "Examination": ("examination", False),
    "Library deposit (refundable)": ("library_deposit", True),
}
SCHOLARSHIPS = {"merit": admissions_seed.SCHOLARSHIP, "none": ""}  # "" is no scholarship (A1)
# The staff of the accounts seed who act here; each key is also the role they need.
STAFF_KEYS = ("admissions_officer", "registrar", "accounts_officer")
# Evaluation data (K-9): the population has none of these, so every applicant gets the same
# values, chosen to pass the form and the DCA rule (adult, so a guardian is optional).
DATE_OF_BIRTH = dt.date(2006, 6, 15)
CLASS_12_PERCENT = Decimal("60.00")
ADDRESS, PIN_CODE = "Indore", "452001"
EMAIL_DOMAIN = "eval.example"  # L62(f): the reserved .example domain
MOBILE_CODE = "123456"  # L-02, L52(f): the fixed development code
PDF = b"%PDF-1.4\n% evaluation placeholder\n%%EOF\n"  # one file per checklist document


class Command(BaseCommand):
    help = "Load an evaluation population (evals/generators/README.md section 1) for EC-13."

    def add_arguments(self, parser: Any) -> None:
        parser.add_argument("population", type=Path)
        parser.add_argument("--out", type=Path, required=True, help="Where to write the ids.")

    def handle(self, *args: Any, **options: Any) -> None:
        if not options["out"].parent.is_dir():  # the ids file is written after the commit
            raise CommandError(f"No folder {options['out'].parent} for --out. Nothing was loaded.")
        population = json.loads(options["population"].read_text(encoding="utf-8"))
        started = time.monotonic()
        ids = load_population(population)
        seconds = time.monotonic() - started
        # After the commit, so a refused run leaves no ids file. Ids and counts only (K-9).
        options["out"].write_text(json.dumps(ids, indent=2, sort_keys=True) + "\n", "utf-8")
        loaded = sum(place["applicants"] for place in ids["programmes"])
        self.stdout.write(f"Loaded {loaded} applicants into {DEMO_ORG_ID} in {seconds:.0f} s.")
        self.stdout.write(f"Ids written to {options['out']}.")


def load_population(population: dict[str, Any]) -> dict[str, Any]:
    """Check, then load every applicant, in one transaction. Returns the ids file's content."""
    password = settings.DEMO_PASSWORD
    if password is None:
        raise CommandError(
            "Set CAMPUS_DEMO_PASSWORD: the applicants' accounts take it (K-16 N2). "
            "Nothing was loaded."
        )
    places, applicants = read_population(population)
    year, first = number_parts(applicants[0])
    with org_transaction(DEMO_ORG_ID):
        if not Organization.objects.filter(pk=DEMO_ORG_ID).exists():
            raise CommandError(
                f"The demo organisation {DEMO_ORG_ID} does not exist: run "
                "`manage.py seed_demo` first."
            )
        staff = staff_ids()
        for applicant in applicants:
            refuse_if_taken(applicant["application_number"])
        found = {key: find_existing(key, place.heads) for key, place in places.items()}
        officer = staff["admissions_officer"]
        # next_number takes the counter's next value and locks its row until the commit.
        last = admissions.next_number("APP", year, officer) - 1
        if last >= first:
            raise CommandError(
                f"The APP counter of {year} is at {last}, at or past the population's first "
                f"number {first}. Nothing was loaded."
            )
        clock_before = Organization.objects.values_list(
            "demo_clock_start", "demo_clock_started_at"
        ).get(pk=DEMO_ORG_ID)
        clock.start_demo_clock(DEMO_ORG_ID, LOAD_CLOCK_START)
        made = {key: make_place(staff, place, found[key]) for key, place in places.items()}
        bank_account_id = finance_selectors.bank_account_id(BANK_ACCOUNT) or (
            finance.create_bank_account(name=BANK_ACCOUNT, actor_id=staff["accounts_officer"])
        )
        admissions.set_counter("APP", year, first - 1, officer)
        for applicant in applicants:
            place_ids = made[applicant["programme"], applicant["intake"]]
            load_applicant(staff, place_ids, applicant, password)
        admissions.set_counter("APP", year, last, officer)  # the story's next number again
        restore_clock(*clock_before)
    return {
        "organization_id": str(DEMO_ORG_ID),
        "bank_account_id": str(bank_account_id),
        "programmes": [
            {
                "programme": place.code,
                "intake": place.intake,
                "applicants": place.applicants,
                **{name: str(value) for name, value in made[key].items()},
            }
            for key, place in places.items()
        ],
    }


@dataclass(frozen=True)
class Place:
    """One programme and intake of the population, with its applicant count."""

    code: str
    name: str
    intake: str
    heads: list[finance.FeeHeadInput]
    applicants: int


def read_population(
    population: dict[str, Any],
) -> tuple[dict[tuple[str, str], Place], list[dict[str, Any]]]:
    """The places that have applicants, and the applicants in number order. Refuses a head
    name outside HEAD_CODES (K-16 N4), an unknown scholarship or programme."""
    if (population.get("format"), population.get("format_version")) != (FORMAT, 1):
        raise CommandError(f"Not a {FORMAT} file of format version 1. Nothing was loaded.")
    applicants = sorted(population["applicants"], key=number_parts)
    if not applicants:
        raise CommandError("The population has no applicants. Nothing was loaded.")
    counts = Counter((a["programme"], a["intake"]) for a in applicants)
    places = {}
    for record in population["programmes"]:
        key = (record["code"], record["intake"])
        if counts[key]:
            places[key] = Place(
                record["code"], record["name"], record["intake"], fee_heads(record), counts[key]
            )
    for applicant in applicants:
        number = applicant["application_number"]
        if (applicant["programme"], applicant["intake"]) not in places:
            raise CommandError(
                f"{number}: {applicant['programme']} {applicant['intake']} is not one of the "
                "population's programmes. Nothing was loaded."
            )
        if applicant["scholarship"] not in SCHOLARSHIPS:
            raise CommandError(
                f"{number}: unknown scholarship {applicant['scholarship']!r} (merit or none). "
                "Nothing was loaded."
            )
    return places, applicants


def fee_heads(record: dict[str, Any]) -> list[finance.FeeHeadInput]:
    heads = []
    for head in record["fee_heads"]:
        if head["name"] not in HEAD_CODES:
            raise CommandError(
                f"{record['code']}: the fee head {head['name']!r} has no code here "
                f"(K-16 N4: {', '.join(HEAD_CODES)}). Nothing was loaded."
            )
        head_code, refundable = HEAD_CODES[head["name"]]
        heads.append(finance.FeeHeadInput(head_code, amount_paise(head["amount"]), refundable))
    return heads


def number_parts(applicant: dict[str, Any]) -> tuple[int, int]:
    """APP-2026-0301 is (2026, 301)."""
    _app, year, sequence = applicant["application_number"].split("-")
    return int(year), int(sequence)


def staff_ids() -> dict[str, uuid.UUID]:
    """The accounts seed's officer, registrar and accounts officer, each holding the role."""
    found = {}
    for key, _full_name, email_name, role in accounts_seed.STAFF:
        if key in STAFF_KEYS:
            email = f"{email_name}@{accounts_seed.EMAIL_DOMAIN}"
            user_id = account_selectors.user_id_by_email(email)
            roles = account_selectors.user_roles(user_id) if user_id else None
            if user_id is None or role.value not in (roles or ()):
                raise CommandError(
                    f"The demo organisation has no {key} {email}: run `manage.py seed_demo` "
                    "first. Nothing was loaded."
                )
            found[key] = user_id
    return found


def refuse_if_taken(number: str) -> None:
    try:
        admissions_selectors.application_owner(number)
    except ApiError:  # NOT_FOUND: the number is free
        return
    raise CommandError(f"{number} already exists: a population loads once. Nothing was loaded.")


def find_existing(
    key: tuple[str, str], heads: list[finance.FeeHeadInput]
) -> tuple[uuid.UUID | None, uuid.UUID | None, uuid.UUID | None]:
    """The programme (by code), intake (by label) and an approved fee structure with these
    heads, where they exist. Heads are compared sorted by code (K-16); an approved structure
    with other heads stops the run."""
    programme_id, intake_id = admissions_selectors.programme_intake_ids(*key)
    if programme_id is None or intake_id is None:
        return programme_id, intake_id, None
    wanted = sorted((h.code, h.amount_paise, h.refundable) for h in heads)
    structures = finance_selectors.approved_fee_structures(programme_id, intake_id)
    for structure in structures:
        if sorted((h.code, h.amount_paise, h.refundable) for h in structure.heads) == wanted:
            return programme_id, intake_id, structure.id
    if structures:
        theirs = [
            sorted((h.code, h.amount_paise, h.refundable) for h in s.heads) for s in structures
        ]
        raise CommandError(
            f"{key[0]} {key[1]} has an approved fee structure whose heads (code, paise, "
            f"refundable) differ from the population's. Population: {wanted}. App: {theirs}. "
            "Nothing was loaded."
        )
    return programme_id, intake_id, None


def make_place(
    staff: dict[str, uuid.UUID],
    place: Place,
    found: tuple[uuid.UUID | None, uuid.UUID | None, uuid.UUID | None],
) -> dict[str, uuid.UUID]:
    """The programme, intake, eligibility rule and fee structure of one place, made where
    `found` has none, and a section of its own with a seat for each applicant."""
    officer, registrar = staff["admissions_officer"], staff["registrar"]
    registrar_roles = account_selectors.user_roles(registrar) or frozenset()
    programme_id, intake_id, fee_structure_id = found
    if programme_id is None:
        programme_id = admissions.create_programme(
            officer, code=place.code, name=place.name, document_checklist=admissions_seed.CHECKLIST
        ).id
    if intake_id is None:
        intake_id = admissions.create_intake_for(
            officer,
            programme_id=programme_id,
            label=place.intake,
            year=int(place.intake[-4:]),  # "January 2027" is an intake of 2027
        )
    key = admissions.eligibility_setting_key(place.code)
    try:
        get_setting(key)
    except SettingMissing:
        propose_and_approve_setting(
            organization_id=DEMO_ORG_ID,
            key=key,
            value=admissions_seed.ELIGIBILITY,
            source="The DCA rule of the admissions seed; evaluation programme (K-9)",
            registrar_id=registrar,
            registrar_roles=registrar_roles,
        )
    section_id = admissions.create_section_in(
        officer, intake_id=intake_id, name=SECTION_NAME, capacity=place.applicants
    )
    if fee_structure_id is None:
        proposed = finance.create_fee_structure(
            programme_id=programme_id,
            intake_id=intake_id,
            name=f"{place.code} {place.intake} (evaluation)",
            source="evals/generators/README.md section 1",
            heads=place.heads,
            scholarship_code=admissions_seed.SCHOLARSHIP,
            scholarship_head_code=admissions_seed.SCHOLARSHIP_HEAD,
            scholarship_percent=admissions_seed.SCHOLARSHIP_PERCENT,
            instalment_shares=admissions_seed.INSTALMENT_SHARES,
            later_due_dates=admissions_seed.LATER_DUE_DATES,
            actor_id=staff["accounts_officer"],
        )
        decide_approval(
            proposed.approval_id,
            approve=True,
            note="",
            user_id=registrar,
            user_roles=registrar_roles,
        )
        fee_structure_id = proposed.fee_structure_id
    return {
        "programme_id": programme_id,
        "intake_id": intake_id,
        "section_id": section_id,
        "fee_structure_id": fee_structure_id,
    }


def restore_clock(start: dt.datetime | None, started_at: dt.datetime | None) -> None:
    """K-16 N3: the clock as it was before the load: off, or on at the story time it would
    show had the load not moved it."""
    if start is None or started_at is None:
        clock.stop_demo_clock(DEMO_ORG_ID)
    else:
        clock.start_demo_clock(DEMO_ORG_ID, clock.story_time(start, started_at, timezone.now()))


def amount_paise(text: str) -> int:
    """README money (rupees with two decimals) in integer paise (TR-DAT-02), through core's
    one helper (L46), which never rounds."""
    try:
        return money.paise(Decimal(text))
    except (ArithmeticError, ValueError):  # not a number, or more than two decimal places
        raise CommandError(f"{text!r} is not an amount in rupees. Nothing was loaded.") from None


def load_applicant(
    staff: dict[str, uuid.UUID],
    place: dict[str, uuid.UUID],
    applicant: dict[str, Any],
    password: str,
) -> None:
    """K-16 B1 for one applicant; any refusal stops the run, naming the application."""
    officer = staff["admissions_officer"]
    number = applicant["application_number"]
    name, guardian = applicant["applicant_name"], applicant["guardian_name"]
    mobile = f"95{number_parts(applicant)[1]:08d}"
    reply_date = dt.date.fromisoformat(applicant["reply_date"])
    try:
        enquiry = admissions.create_enquiry(
            officer,
            source="form",
            full_name=name,
            mobile=mobile,
            date_of_birth=DATE_OF_BIRTH,
            next_contact_date=None,
        ).enquiry
        fields = admissions.ApplicationFields(
            full_name=name,
            date_of_birth=DATE_OF_BIRTH,
            mobile=mobile,
            email=f"{number.lower()}@{EMAIL_DOMAIN}",
            address=ADDRESS,
            pin_code=PIN_CODE,
            class_12_percent=CLASS_12_PERCENT,
            guardian_name=guardian,
            guardian_relation=applicant["guardian_relation"],
            guardian_email=f"guardian.{number.lower()}@{EMAIL_DOMAIN}" if guardian else "",
        )
        created = admissions.create_application(
            officer,
            enquiry_id=enquiry.id,
            programme_id=place["programme_id"],
            intake_id=place["intake_id"],
            fields=fields,
            password=password,
            mobile_code=MOBILE_CODE,
        ).application
        if created.application_no != number:
            raise CommandError(
                f"{number}: the app gave the number {created.application_no}; nothing was loaded."
            )
        uploaded = [
            admissions.upload_document(
                officer,
                application_no=number,
                kind=document.kind,
                upload=SimpleUploadedFile(f"{document.kind}.pdf", PDF),
            )
            for document in created.documents
        ]
        admissions.submit(officer, application_no=number)
        for document in uploaded:
            assert document.id is not None  # an uploaded file has its record
            admissions.decide_document(officer, document_id=document.id, verify=True, reason="")
        admissions.recommend(officer, application_no=number)
        admissions.approve_offer(
            staff["registrar"],
            application_no=number,
            section_id=place["section_id"],
            reply_by=dt.datetime.combine(reply_date, REPLY_TIME, tzinfo=IST),
            fee_structure_id=place["fee_structure_id"],
            scholarship_code=SCHOLARSHIPS[applicant["scholarship"]],
        )
    except ApiError as refusal:
        raise CommandError(f"{number}: {refusal} {refusal.fields}; nothing was loaded.") from None
    check_plan(applicant, finance_selectors.fee_plan_for_application(created.id))


def check_plan(applicant: dict[str, Any], plan: FeePlanView | None) -> None:
    """The plan the offer made must be the population's: the payable and each instalment's
    number, amount in paise and due date. Neither side is adjusted to agree."""
    wanted = (
        amount_paise(applicant["payable"]),
        [(i["number"], amount_paise(i["amount"]), i["due_date"]) for i in applicant["instalments"]],
    )
    made = None
    if plan is not None:
        made = (
            plan.payable_paise,
            [(i.number, i.amount_paise, i.due_date.isoformat()) for i in plan.instalments],
        )
    if made != wanted:
        raise CommandError(
            f"{applicant['application_number']}: the fee plan differs (payable in paise, then "
            f"number, paise and due date of each instalment). Population: {wanted}. "
            f"App: {made}. Nothing was loaded."
        )
