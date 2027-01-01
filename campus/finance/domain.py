"""Campus Finance rules as pure functions (TR-ARC-03).

No Django, no database, no clock and no AI gateway: every input is an argument, so each rule
can be unit-tested against the numbers in docs/02 §5 and docs/04 §3 (TR-TST-01).

- Money is integer paise (TR-DAT-02). Rupee rounding happens only in `split_into_instalments`.
- Dates (due dates, value dates) are calendar dates in the organisation's time zone (TR-DAT-03).
- Institution policy (fee heads, scholarship rule, instalment shares and dates) is passed in by
  the caller, who reads it from the approved fee structure tables (TR-ARC-09, D-22).
- The automatic-match rule is fixed by D-03 and is not a settings row, so its numbers live
  here (`AUTOMATIC_MATCH_MIN_SCORE`, `AUTOMATIC_MATCH_MIN_GAP`).
"""

import csv
import io
import math
import re
from collections.abc import Collection, Hashable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from enum import StrEnum
from fractions import Fraction
from uuid import UUID

from rapidfuzz import fuzz
from rapidfuzz.distance import Indel

# ---------------------------------------------------------------------------------------------
# Fee plan: REQ-FIN-02, REQ-FIN-03, docs/02 §5.1, docs/03 §4.1
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class FeeHead:
    code: str  # for example "tuition"
    amount_paise: int
    refundable: bool = False  # REQ-FIN-03: the library deposit


@dataclass(frozen=True)
class ScholarshipRule:
    head_code: str  # the fee head the percentage is taken from
    percent: int  # whole percent, 0 to 100


@dataclass(frozen=True)
class PlannedInstalment:
    number: int  # 1, 2, 3
    amount_paise: int
    due_date: date


@dataclass(frozen=True)
class FeePlanFigures:
    total_paise: int
    scholarship_paise: int
    payable_paise: int
    refundable_paise: int  # REQ-FIN-03: kept as a separate balance by the service
    instalments: tuple[PlannedInstalment, ...]


def scholarship_paise(heads: Sequence[FeeHead], rule: ScholarshipRule) -> int:
    """REQ-FIN-02: the scholarship amount, a percentage of one fee head."""
    if not 0 <= rule.percent <= 100:
        raise ValueError("scholarship percent must be between 0 and 100")
    for head in heads:
        if head.code == rule.head_code:
            # Whole paise, rounded down; exact for whole-rupee heads and whole percents.
            return head.amount_paise * rule.percent // 100
    raise ValueError(f"no fee head {rule.head_code!r} for the scholarship")


def split_into_instalments(payable_paise: int, shares_percent: Sequence[int]) -> list[int]:
    """docs/03 §4.1: each share rounded down to whole rupees; the last takes the remainder.

    This is the only place where rupee rounding happens (TR-DAT-02).
    """
    if payable_paise < 0:
        raise ValueError("payable amount cannot be negative")
    if not shares_percent or sum(shares_percent) != 100 or min(shares_percent) <= 0:
        raise ValueError("instalment shares must be positive and add up to 100")
    amounts = []
    for share in shares_percent[:-1]:
        share_paise = payable_paise * share // 100  # rounded down to whole paise
        whole_rupees = share_paise // 100  # rounded down to whole rupees
        amounts.append(whole_rupees * 100)
    amounts.append(payable_paise - sum(amounts))
    return amounts


def fee_plan(
    heads: Sequence[FeeHead],
    scholarship: ScholarshipRule | None,
    shares_percent: Sequence[int],
    due_dates: Sequence[date],
) -> FeePlanFigures:
    """REQ-FIN-02: payable = sum of fee heads - scholarship, split into instalments.

    `due_dates[0]` is the admission reply date (docs/02 §5.1, D-05).
    """
    if any(head.amount_paise < 0 for head in heads):
        raise ValueError("fee head amounts cannot be negative")
    if len(due_dates) != len(shares_percent):
        raise ValueError("one due date is needed for each instalment share")
    total = sum(head.amount_paise for head in heads)
    discount = scholarship_paise(heads, scholarship) if scholarship else 0
    payable = total - discount
    amounts = split_into_instalments(payable, shares_percent)
    instalments = tuple(
        PlannedInstalment(number=n, amount_paise=amount, due_date=due)
        for n, (amount, due) in enumerate(zip(amounts, due_dates, strict=True), start=1)
    )
    return FeePlanFigures(
        total_paise=total,
        scholarship_paise=discount,
        payable_paise=payable,
        refundable_paise=sum(head.amount_paise for head in heads if head.refundable),
        instalments=instalments,
    )


def fee_structure_problem(
    heads: Sequence[FeeHead],
    scholarship: ScholarshipRule | None,
    shares_percent: Sequence[int],
    *,
    later_due_dates: int,
) -> tuple[str, str] | None:
    """REQ-FIN-01, TR-API-06: the argument of a proposed fee structure that is wrong, and why;
    None when the structure can make fee plans. `later_due_dates` is how many were given."""
    codes = [head.code for head in heads]
    if not heads or len(set(codes)) != len(codes) or any(h.amount_paise < 0 for h in heads):
        return "heads", "at least one fee head, each with its own code and an amount of 0 or more"
    if not shares_percent or sum(shares_percent) != 100 or min(shares_percent) <= 0:
        return "instalment_shares", "instalment shares must be positive and add up to 100"
    if later_due_dates != len(shares_percent) - 1:
        return "later_due_dates", "one due date for each instalment after the first"
    if scholarship is not None and not 0 <= scholarship.percent <= 100:
        return "scholarship_percent", "a whole percent from 0 to 100"
    if scholarship is not None and scholarship.head_code not in codes:
        return "scholarship_head_code", "not one of the fee heads"
    return None


# ---------------------------------------------------------------------------------------------
# Bank statement: REQ-FIN-04, REQ-FIN-05, D-16, TR-CON-03
# ---------------------------------------------------------------------------------------------


class LineStatus(StrEnum):
    """Status of a statement line (docs/03 §3.2, table statement_line; REQ-FIN-05, D-16)."""

    NEW = "new"
    DUPLICATE = "duplicate"


def statement_difference_paise(
    opening_paise: int,
    credits_paise: Iterable[int],
    debits_paise: Iterable[int],
    closing_paise: int,
) -> int:
    """REQ-FIN-04: opening + credits - debits - closing.

    `opening_paise` and `closing_paise` are the balances sent with the file (REQ-FIN-04).
    0 means the file balances. Anything else is the difference to show, and the file is refused.
    """
    return opening_paise + sum(credits_paise) - sum(debits_paise) - closing_paise


NARRATION_MAX_CHARACTERS = 200  # REQ-FIN-04


@dataclass(frozen=True)
class StatementRow:
    """The fields of one statement row that `row_is_malformed` checks (REQ-FIN-04)."""

    number: int  # the row number given back when the file is refused
    value_date: date
    credit_paise: int | None  # None on a debit row
    narration: str
    debit_paise: int | None = None  # None on a credit row


def row_is_malformed(row: StatementRow, *, today: date) -> bool:
    """REQ-FIN-04: True if the row is malformed (it has at least one of `row_problems`)."""
    return bool(row_problems(row, today=today))


def row_problems(row: StatementRow, *, today: date) -> list[str]:
    """REQ-FIN-04: why the row is malformed, one reason per problem; [] for a good row. The
    refusal shows the reasons beside the row's line number (browser run 1, F13).

    `today` is the business date from core's demo clock (decision note 003), in the
    organisation's time zone (TR-DAT-03).

    A row must carry exactly one amount, a credit or a debit: a row with both or with neither
    is malformed (`BAD_ROW`, ruling in reports/gates.md, G0 addendum 2).
    """
    problems = []
    if row.credit_paise is not None and row.debit_paise is not None:
        problems.append("the row has both a credit and a debit")
    if row.credit_paise is None and row.debit_paise is None:
        problems.append("the row has neither a credit nor a debit")
    if row.value_date > today:
        problems.append(f"the value date {row.value_date} is after today ({today})")
    if row.credit_paise is not None and row.credit_paise <= 0:
        problems.append("the credit is not above 0")
    if row.debit_paise is not None and row.debit_paise <= 0:
        problems.append("the debit is not above 0")  # L47: like a row with no amount
    if len(row.narration) > NARRATION_MAX_CHARACTERS:
        problems.append(f"the narration is longer than {NARRATION_MAX_CHARACTERS} characters")
    return problems


def malformed_row_numbers(rows: Iterable[StatementRow], *, today: date) -> list[int]:
    """REQ-FIN-04, TR-CON-03: the numbers of the malformed rows, in file order; [] if none."""
    return [row.number for row in rows if row_is_malformed(row, today=today)]


@dataclass(frozen=True)
class StatementFileRow:
    """One data row of a statement file, read by `read_statement_csv`."""

    line_number: int  # the file line number (header = line 1; G0 addendum 2)
    value_date: date
    narration: str
    bank_reference: str
    credit_paise: int | None
    debit_paise: int | None

    def as_checked_row(self) -> StatementRow:
        return StatementRow(
            number=self.line_number,
            value_date=self.value_date,
            credit_paise=self.credit_paise,
            narration=self.narration,
            debit_paise=self.debit_paise,
        )


@dataclass(frozen=True)
class StatementFile:
    rows: tuple[StatementFileRow, ...]
    # Rows whose columns, date, amount or reference are unusable: (file line number, why).
    unreadable: tuple[tuple[int, str], ...]


# Lock K17 (reports/plans/wave-1-early-locks.md): the exact header of a statement file.
STATEMENT_HEADER = ("value_date", "narration", "bank_reference", "credit", "debit")


# Lock K17: plain decimal notation only, the digits 0 to 9 with an optional point and one or two
# decimals. No sign, no separator, no exponent (F1: "1E+999990" would be a million digits).
PLAIN_RUPEES = re.compile(r"[0-9]+(\.[0-9]{1,2})?")

# TR-DAT-02: paise are stored as PostgreSQL bigint, whose largest value is this.
BIGINT_MAX = 9_223_372_036_854_775_807


def rupees_to_paise(text: str) -> int | None:
    """A rupee amount in plain notation ("28600.00") as paise; None if it is not one or its
    paise do not fit bigint."""
    if not PLAIN_RUPEES.fullmatch(text):
        return None
    rupees = Decimal(text)
    if rupees > Decimal(BIGINT_MAX) / 100:  # compared before multiplying: no huge number made
        return None
    return int(rupees * 100)


def read_statement_csv(text: str) -> StatementFile | None:
    """TR-SEC-16, lock K17: read a statement CSV; None if the header is not the K17 header.

    A row whose date is not an ISO date, whose amount is not rupees in plain notation with at
    most two decimals that fit bigint (`rupees_to_paise`), whose reference is empty or whose
    column count is wrong cannot be imported; its line
    number and the reason are listed in `unreadable` and the caller refuses the file (BAD_ROW).
    An empty amount cell means "no amount" (exactly one must be filled, `row_is_malformed`).
    """
    reader = csv.reader(io.StringIO(text, newline=""))
    header = next(reader, None)
    if header is None or tuple(cell.strip() for cell in header) != STATEMENT_HEADER:
        return None
    rows = []
    unreadable = []
    for line_number, cells in enumerate(reader, start=2):
        if not cells:
            continue  # a blank line
        row = _statement_row(line_number, cells)
        if isinstance(row, str):
            unreadable.append((line_number, row))
        else:
            rows.append(row)
    return StatementFile(rows=tuple(rows), unreadable=tuple(unreadable))


def _statement_row(line_number: int, cells: list[str]) -> StatementFileRow | str:
    """The row, or why it cannot be read (F13)."""
    if len(cells) != len(STATEMENT_HEADER):
        return f"the row has {len(cells)} columns instead of {len(STATEMENT_HEADER)}"
    day, narration, reference, credit, debit = cells
    try:
        value_date = date.fromisoformat(day.strip())
    except ValueError:
        return "the value date is not a date written as YYYY-MM-DD"
    amounts: list[int | None] = []
    for name, cell in (("credit", credit.strip()), ("debit", debit.strip())):
        paise = rupees_to_paise(cell) if cell else None
        if cell and paise is None:
            return f"the {name} is not an amount in rupees with at most two decimals"
        amounts.append(paise)
    if not reference.strip():
        return "the row has no bank reference"
    return StatementFileRow(
        line_number=line_number,
        value_date=value_date,
        narration=narration,
        bank_reference=reference.strip(),
        credit_paise=amounts[0],
        debit_paise=amounts[1],
    )


def classify_statement_lines(
    bank_references: Sequence[str], known_references: Collection[str]
) -> list[LineStatus]:
    """REQ-FIN-05: a bank reference already known for this bank account is a duplicate.

    `known_references` are the references already stored for the same bank account. A
    reference that appears twice in one file is new the first time and a duplicate after that.
    """
    seen = set(known_references)
    statuses = []
    for reference in bank_references:
        if reference in seen:
            statuses.append(LineStatus.DUPLICATE)
        else:
            statuses.append(LineStatus.NEW)
            seen.add(reference)
    return statuses


# ---------------------------------------------------------------------------------------------
# Match score points: docs/02 §5.1 (100 points), docs/03 §4.2
# ---------------------------------------------------------------------------------------------

# Stored with every suggestion and allocation (REQ-FIN-07, docs/03 §4.2). Change it whenever
# the points below, the date window or the name similarity change.
MATCH_FORMULA_VERSION = "match-1.0"

AMOUNT_POINTS = 40  # amount equals the amount still due on this instalment
AMOUNT_POINTS_TOTAL_DUE = 15  # amount equals the student's total due
REFERENCE_POINTS = 30
NAME_POINTS = 20
DATE_POINTS = 10
DATE_WINDOW_DAYS = 7


# ---------------------------------------------------------------------------------------------
# Name similarity: TR-ALG-01, decision note 006 (method and calibration)
# ---------------------------------------------------------------------------------------------

# Credit for an initial matched to a word ("K" for "KUMAR"), as a share of the letters of both.
# Calibrated in decision note 006 on the public TR-ALG-01 case "SANJAY K VERMA" vs
# "Sanjay Kumar Verma": (12 + 10 + 6 x credit) / 28 = 0.90 gives credit = 8/15.
# A Fraction, not the float 8 / 15, so that an exact half of a point stays exact and rounds
# up (TR-ALG-01, finding V-spec-fin-03).
INITIAL_CREDIT = Fraction(8, 15)

# rapidfuzz `fuzz.ratio` (0 to 100) from which two different words count as one spelling.
# Not fixed by the public cases; a judgement recorded in decision note 006.
CLOSE_SPELLING_CUTOFF = 80


def name_words(name: str) -> list[str]:
    """Normalise a name: upper case, anything other than A to Z becomes a space, split."""
    return re.sub(r"[^A-Z]+", " ", name.upper()).split()


def exact_name_similarity(payer_name: str, person_name: str) -> Fraction:
    """TR-ALG-01: similarity from 0 to 1 of a payer name and a student or guardian name, exact.

    The method of decision note 006. Words of the two names are paired in three steps, each
    word used at most once:
      1. identical words;
      2. an initial with a word that starts with that letter (in either name);
      3. rapidfuzz on the remaining words: a close spelling (ratio >= CLOSE_SPELLING_CUTOFF).
    The similarity is the share of all letters of both names that the pairs explain. If no
    whole word (two letters or more) is identical or a close spelling, the similarity is 0.

    Every step adds an exact number of letters, so the result is a Fraction with no rounding
    error. `score_match` gives the points from this exact value.
    """
    payer = name_words(payer_name)
    person = name_words(person_name)
    all_letters = sum(len(word) for word in payer) + sum(len(word) for word in person)
    explained = Fraction(0)
    whole_word_found = False

    # Step 1: identical words explain all their letters in both names.
    for word in list(payer):
        if word in person:
            payer.remove(word)
            person.remove(word)
            explained += 2 * len(word)
            if len(word) >= 2:
                whole_word_found = True

    # Step 2: initials, first those the payer wrote, then those in the stored name.
    for initials, words in ((payer, person), (person, payer)):
        for initial in [word for word in initials if len(word) == 1]:
            for word in words:
                if len(word) >= 2 and word[0] == initial:
                    initials.remove(initial)
                    words.remove(word)
                    explained += INITIAL_CREDIT * (1 + len(word))
                    break

    # Step 3: rapidfuzz on the remainder. fuzz.ratio picks the closest spelling and applies the
    # cutoff. The letters the two spellings share, counted in both words, are
    # (letters of both) - (Indel distance: letters deleted or inserted to turn one into the
    # other). This whole number equals ratio / 100 x (letters of both), without float error.
    for word in [w for w in payer if len(w) >= 2]:
        best_word, best_ratio = "", 0.0
        for other in person:
            if len(other) >= 2:
                ratio = fuzz.ratio(word, other, score_cutoff=CLOSE_SPELLING_CUTOFF)
                if ratio > best_ratio:
                    best_word, best_ratio = other, ratio
        if best_word:
            payer.remove(word)
            person.remove(best_word)
            explained += len(word) + len(best_word) - Indel.distance(word, best_word)
            whole_word_found = True

    if not whole_word_found:
        return Fraction(0)
    return explained / all_letters


def name_similarity(payer_name: str, person_name: str) -> float:
    """TR-ALG-01: `exact_name_similarity` as a float from 0.0 to 1.0, for display and storage."""
    return float(exact_name_similarity(payer_name, person_name))


def name_points(similarity: Fraction | float) -> int:
    """TR-ALG-01: the name points, similarity x 20 rounded half up.

    Half up is floor(x + 1/2); Python's round() rounds half to even (decision note 006). Given
    the Fraction from `exact_name_similarity`, as `score_match` does, the result is exact.
    """
    return math.floor(similarity * NAME_POINTS + Fraction(1, 2))


# ---------------------------------------------------------------------------------------------
# Payer name: TR-ALG-01, TR-INT-02, decision note 006 ("Where the payer name comes from")
# ---------------------------------------------------------------------------------------------

# The channel words a narration starts with (TR-INT-02).
PAYMENT_CHANNELS = frozenset({"UPI", "NEFT", "IMPS", "RTGS"})


def payer_name_from_narration(narration: str) -> str:
    """Decision note 006: the payer name read from a bank narration, or "" if there is none.

    "UPI-SANJAY K VERMA-COLLEGE FEE" gives "SANJAY K VERMA". The narration is split on "-";
    the name is the second part, but only when the first part is a channel word. A name that
    contains a dash is cut at the dash.
    """
    parts = narration.split("-")
    if len(parts) >= 2 and parts[0].strip().upper() in PAYMENT_CHANNELS:
        return parts[1].strip()
    return ""


# ---------------------------------------------------------------------------------------------
# Match score: REQ-FIN-06, REQ-FIN-07, docs/02 §5.1, docs/03 §4.2
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class PaymentFacts:
    amount_paise: int
    value_date: date
    narration: str
    payer_name: str  # from `payer_name_from_narration` (decision note 006)


@dataclass(frozen=True)
class InstalmentFacts:
    amount_due_paise: int  # amount still due on the open instalment
    due_date: date


@dataclass(frozen=True)
class StudentFacts:
    """The person the fee plan belongs to: an applicant with an offer, or a student."""

    name: str
    application_number: str  # for example APP-2026-0187
    student_number: str  # for example STU-27-0034; "" before enrolment
    total_due_paise: int  # amount still due on all of the student's open instalments


@dataclass(frozen=True)
class MatchScore:
    total: int
    amount_points: int
    reference_points: int
    name_points: int
    date_points: int
    name_similarity: float
    reasons: tuple[str, ...]
    version: str = MATCH_FORMULA_VERSION


def reference_found(narration: str, reference: str) -> bool:
    """REQ-FIN-06: the reference appears in the narration as a whole word, in any case.

    "APP-2026-0187" is found in "UPI-APP-2026-0187-FEE" but not in "APP-2026-01870".
    """
    if not reference:
        return False
    pattern = r"(?<![A-Z0-9])" + re.escape(reference.upper()) + r"(?![A-Z0-9])"
    return re.search(pattern, narration.upper()) is not None


def score_match(
    payment: PaymentFacts,
    instalment: InstalmentFacts,
    student: StudentFacts,
    guardian_names: Sequence[str],
) -> MatchScore:
    """REQ-FIN-07: score one payment against one open instalment (100 points, docs/02 §5.1)."""
    reasons = []

    reference = 0
    if reference_found(payment.narration, student.application_number) or reference_found(
        payment.narration, student.student_number
    ):
        reference = REFERENCE_POINTS
        reasons.append("reference found")  # AC-FIN-03

    amount = 0
    if payment.amount_paise == instalment.amount_due_paise:
        amount = AMOUNT_POINTS
        reasons.append("amount equals the instalment due")
    elif payment.amount_paise == student.total_due_paise:
        amount = AMOUNT_POINTS_TOTAL_DUE
        reasons.append("amount equals the total due")

    # The exact similarity, so that the points are rounded exactly (TR-ALG-01).
    similarity = max(
        (
            exact_name_similarity(payment.payer_name, name)
            for name in [student.name, *guardian_names]
        ),
        default=Fraction(0),
    )
    name = name_points(similarity)
    if name > 0:
        reasons.append(f"name similarity {float(similarity):.2f}")

    days_apart = abs((payment.value_date - instalment.due_date).days)
    when = DATE_POINTS if days_apart <= DATE_WINDOW_DAYS else 0
    if when:
        reasons.append(f"value date within {DATE_WINDOW_DAYS} days of the due date")

    return MatchScore(
        total=amount + reference + name + when,
        amount_points=amount,
        reference_points=reference,
        name_points=name,
        date_points=when,
        name_similarity=float(similarity),
        reasons=tuple(reasons),
    )


# REQ-FIN-08 with D-03 (docs/02 §5.1): the automatic-match rule. Fixed by D-03, not a settings
# row (TR-ARC-09 does not list it).
AUTOMATIC_MATCH_MIN_SCORE = 90
AUTOMATIC_MATCH_MIN_GAP = 15


def choose_automatic_match(
    totals: Sequence[int],
    *,
    min_score: int = AUTOMATIC_MATCH_MIN_SCORE,
    min_gap: int = AUTOMATIC_MATCH_MIN_GAP,
) -> int | None:
    """REQ-FIN-08 with D-03: which candidate to match automatically, or None for the queue.

    `totals` holds one score per candidate: each fee plan's best instalment (L49). The best
    one is chosen only if it is at least `min_score` and every other candidate is more than
    `min_gap` points below it. A tie at the top, or any doubt, sends the payment to the queue.

    A caller may make the rule stricter but never weaker than D-03: a lower `min_score` or a
    smaller `min_gap` raises ValueError.
    """
    if min_score < AUTOMATIC_MATCH_MIN_SCORE or min_gap < AUTOMATIC_MATCH_MIN_GAP:
        raise ValueError("the automatic-match rule cannot be weaker than D-03 (90 and 15)")
    if not totals:
        return None
    ranked = sorted(totals, reverse=True)
    best = ranked[0]
    if best < min_score:
        return None
    if len(ranked) > 1 and best - ranked[1] <= min_gap:
        return None
    return totals.index(best)


def best_instalment_per_plan(candidates: Sequence[tuple[Hashable, int]]) -> list[int]:
    """L49: one candidate per fee plan, its best-scoring instalment.

    `candidates` holds (fee plan, total) for every scored instalment, in due-date order. The
    result is the index of each plan's best one, plans in first-seen order; a tie inside a
    plan keeps the earlier-due instalment. The automatic rule and the queue use these only.
    """
    best: dict[Hashable, int] = {}
    for index, (plan, total) in enumerate(candidates):
        if plan not in best or total > candidates[best[plan]][1]:
            best[plan] = index
    return list(best.values())


# ---------------------------------------------------------------------------------------------
# Allocation: REQ-FIN-11, REQ-FIN-12, REQ-FIN-13
# ---------------------------------------------------------------------------------------------

OVER_ALLOCATED = "OVER_ALLOCATED"  # error code, docs/03 §5.1


@dataclass(frozen=True)
class InstalmentDue:
    id: UUID
    due_date: date
    amount_due_paise: int  # amount still due


@dataclass(frozen=True)
class Allocation:
    instalment_id: UUID
    amount_paise: int


@dataclass(frozen=True)
class AllocationPlan:
    allocations: tuple[Allocation, ...]
    credit_paise: int  # REQ-FIN-12: money beyond what is due, kept on the student's account


def check_allocations(
    payment_paise: int,
    allocations: Sequence[Allocation],
    amount_due_by_instalment: Mapping[UUID, int],
    *,
    credit_paise: int = 0,
) -> str | None:
    """REQ-FIN-11: OVER_ALLOCATED if the allocations exceed the payment or an amount due.

    Allocations to the same instalment are added together. `credit_paise` is the part kept as
    credit (REQ-FIN-12, L51); it counts against the payment too. Returns None when allowed.
    """
    allocated: dict[UUID, int] = {}
    for allocation in allocations:
        if allocation.amount_paise <= 0:
            raise ValueError("an allocation amount must be positive")
        if allocation.instalment_id not in amount_due_by_instalment:
            raise ValueError("allocation to an unknown instalment")
        allocated[allocation.instalment_id] = (
            allocated.get(allocation.instalment_id, 0) + allocation.amount_paise
        )
    if sum(allocated.values()) + credit_paise > payment_paise:
        return OVER_ALLOCATED
    for instalment_id, amount in allocated.items():
        if amount > amount_due_by_instalment[instalment_id]:
            return OVER_ALLOCATED
    return None


def allocate_earliest_first(
    payment_paise: int, instalments: Sequence[InstalmentDue]
) -> AllocationPlan:
    """REQ-FIN-11: fill the earliest-due open instalment first; the rest is credit (REQ-FIN-12).

    Used unless the payer stated otherwise; then the officer chooses the allocations and
    `check_allocations` checks them.
    """
    left = payment_paise
    allocations = []
    for instalment in sorted(instalments, key=lambda i: i.due_date):
        if left == 0:
            break
        amount = min(left, instalment.amount_due_paise)
        if amount > 0:
            allocations.append(Allocation(instalment.id, amount))
            left -= amount
    return AllocationPlan(allocations=tuple(allocations), credit_paise=left)


def split_adds_up(payment_paise: int, parts_paise: Sequence[int]) -> bool:
    """REQ-FIN-12: the parts of a split payment are positive and add up to it to the paisa."""
    return bool(parts_paise) and min(parts_paise) > 0 and sum(parts_paise) == payment_paise


def deposit_from_instalment_1_paise(
    allocated_to_instalment_1_paise: int, deposit_paise: int
) -> int:
    """REQ-FIN-03: how much of the money allocated to instalment 1 is the refundable deposit.

    The deposit is filled first, up to its full amount; the rest of the money allocated to
    instalment 1 is tuition. `allocated_to_instalment_1_paise` is everything allocated to
    instalment 1 so far, and `deposit_paise` is `FeePlanFigures.refundable_paise`.
    """
    if allocated_to_instalment_1_paise < 0 or deposit_paise < 0:
        raise ValueError("amounts cannot be negative")
    return min(allocated_to_instalment_1_paise, deposit_paise)


def remaining_due(
    instalments: Sequence[InstalmentDue], allocations: Sequence[Allocation]
) -> tuple[InstalmentDue, ...]:
    """REQ-FIN-13: the amount still due on each instalment after the allocations."""
    allocated: dict[UUID, int] = {}
    for allocation in allocations:
        allocated[allocation.instalment_id] = (
            allocated.get(allocation.instalment_id, 0) + allocation.amount_paise
        )
    return tuple(
        InstalmentDue(i.id, i.due_date, i.amount_due_paise - allocated.get(i.id, 0))
        for i in instalments
    )


def balance_due_paise(instalments: Iterable[InstalmentDue]) -> int:
    """REQ-FIN-13: the student's balance, the sum of what is still due on every instalment."""
    return sum(i.amount_due_paise for i in instalments)


def format_receipt_number(year: int, sequence: int) -> str:
    """REQ-FIN-13, TR-DAT-04: display number of a receipt, for example RCT-2026-1129."""
    return f"RCT-{year}-{sequence:04d}"


# ---------------------------------------------------------------------------------------------
# Payment status paths (REQ-FIN-10, D-16, REQ-GEN-06) and the refund two-person rule
# (REQ-FIN-15, D-17)
# ---------------------------------------------------------------------------------------------


class PaymentStatus(StrEnum):
    """REQ-FIN-10. There is no `duplicate` payment: see LineStatus (D-16)."""

    IMPORTED = "imported"
    MATCHED = "matched"
    RECEIPTED = "receipted"
    IN_QUEUE = "in_queue"
    WAITING_FOR_GUARDIAN = "waiting_for_guardian"  # REQ-FIN-09, D-13
    NOT_A_FEE = "not_a_fee"
    REVERSED = "reversed"  # REQ-FIN-14


# REQ-FIN-10: the only allowed status changes of a payment.
PAYMENT_TRANSITIONS: dict[PaymentStatus, frozenset[PaymentStatus]] = {
    PaymentStatus.IMPORTED: frozenset({PaymentStatus.MATCHED, PaymentStatus.IN_QUEUE}),
    PaymentStatus.IN_QUEUE: frozenset(
        {PaymentStatus.MATCHED, PaymentStatus.WAITING_FOR_GUARDIAN, PaymentStatus.NOT_A_FEE}
    ),
    PaymentStatus.WAITING_FOR_GUARDIAN: frozenset({PaymentStatus.IN_QUEUE}),
    PaymentStatus.MATCHED: frozenset({PaymentStatus.RECEIPTED}),
    PaymentStatus.RECEIPTED: frozenset({PaymentStatus.REVERSED}),
    PaymentStatus.REVERSED: frozenset({PaymentStatus.IN_QUEUE}),
    PaymentStatus.NOT_A_FEE: frozenset(),
}


def payment_transition_allowed(current: PaymentStatus, new: PaymentStatus) -> bool:
    """REQ-FIN-10, REQ-GEN-06: may a payment go from `current` to `new`?"""
    return new in PAYMENT_TRANSITIONS[current]


def refund_approval_allowed(*, created_by: UUID, approver: UUID) -> bool:
    """REQ-FIN-15, REQ-GEN-04, D-17: False when the approver is the refund's creator."""
    return created_by != approver


def rejection_note_missing(*, approved: bool, note: str) -> bool:
    """REQ-FIN-15, D-50 (note 013 W-09): True for a reject of a refund or a reversal whose note
    is blank; an approval's note stays optional."""
    return not approved and not note.strip()


# Note 013 W-11: the `status=unmatched` filter of GET /payments.
UNMATCHED_STATUSES = (PaymentStatus.IN_QUEUE, PaymentStatus.WAITING_FOR_GUARDIAN)


def payment_age_days(value_date: date, *, today: date) -> int:
    """D-51, docs/03 §4.2: whole days from the value date to the business date, never below 0."""
    return max((today - value_date).days, 0)


def value_date_cutoff(today: date, *, age_min: int) -> date:
    """Note 013 W-11: a payment at least `age_min` days old has a value date on or before this."""
    return today - timedelta(days=age_min)


# ---------------------------------------------------------------------------------------------
# Status paths of the other finance records (REQ-GEN-06)
# ---------------------------------------------------------------------------------------------


class FeeStructureStatus(StrEnum):
    """REQ-FIN-01, D-22: proposed, then approved or rejected by the registrar."""

    PROPOSED = "proposed"
    APPROVED = "approved"
    REJECTED = "rejected"


FEE_STRUCTURE_TRANSITIONS: dict[str, frozenset[str]] = {
    FeeStructureStatus.PROPOSED: frozenset(
        {FeeStructureStatus.APPROVED, FeeStructureStatus.REJECTED}
    ),
}


class InstalmentStatus(StrEnum):
    """An instalment is open until nothing is due on it (REQ-FIN-13); a reversal reopens it
    (REQ-FIN-14)."""

    OPEN = "open"
    PAID = "paid"


INSTALMENT_TRANSITIONS: dict[str, frozenset[str]] = {
    InstalmentStatus.OPEN: frozenset({InstalmentStatus.PAID}),
    InstalmentStatus.PAID: frozenset({InstalmentStatus.OPEN}),  # REQ-FIN-14, L50(b)
}


class RefundStatus(StrEnum):
    """REQ-FIN-15, D-17: requested by the accounts officer, decided by the finance head."""

    REQUESTED = "requested"
    APPROVED = "approved"
    REJECTED = "rejected"


REFUND_TRANSITIONS: dict[str, frozenset[str]] = {
    RefundStatus.REQUESTED: frozenset({RefundStatus.APPROVED, RefundStatus.REJECTED}),
}
