"""Masking of narration, phone numbers and identity digits in logs and audit records (TR-SEC-15).

Pure functions plus one logging filter; no Django and no database.

Rules:
- A field whose name contains "narration", "identity" or "aadhaar" is replaced by MASK.
- A field whose name contains "phone" or "mobile" keeps only its last four digits.
- In any other text, a phone number or a number of 9 or more digits keeps only its last
  four digits (owner ruling K-92). Its digit groups may be joined by hyphens, dots, slashes
  or one or more spaces, mixed in one number (1234-5678 9012, 1234.5678/9012). Letters
  stuck to its front stay and its digits are masked (id123456789012 -> id********9012).
- Left as they are: readable numbers such as APP-2026-0187, UUIDs and hex ids (digits with
  a letter, "_" or "-" before them inside a word), dates (2026-12-27, 27/12/2026,
  27.12.2026) and times (10:30), which never join a number, and amounts: a dot followed by
  exactly two digits (12345678.90) is a decimal point, not a joiner.
Modules name their sensitive fields accordingly (for example `guardian_mobile`,
`identity_last4`), so the field rules catch them.
"""

import logging
import re
from typing import Any

MASK = "***"

_FULLY_MASKED_FIELDS = ("narration", "identity", "aadhaar")
_PHONE_FIELDS = ("phone", "mobile")

# Not preceded or followed by a letter, digit, "_" or "-": this skips digits that are part
# of a UUID, a hex id or a readable number such as APP-2026-0187.
_ALONE_BEFORE = r"(?<![\w-])"
_ALONE_AFTER = r"(?![\w-])"
# Indian mobile number, optionally with +91 and one space or hyphen in the middle.
_PHONE = re.compile(_ALONE_BEFORE + r"(?:\+91[ -]?)?[6-9]\d{4}[ -]?\d{5}" + _ALONE_AFTER)
# A date (2026-12-27, 2026/12/27, 27/12/2026, 27.12.2026) or a time (10:30). Neither is
# ever part of a long number.
_DATE = r"(?:\d{4}[-./]\d\d?[-./]\d\d?|\d\d?[-./]\d\d?[-./]\d{4})(?!\d)"
_TIME = r"\d\d?:\d\d"
# What may stand between two digits of one long number: a hyphen, a slash, a dot that is
# not the decimal point of an amount (a dot followed by exactly two digits), or one or more
# spaces. What follows a joiner must not be a date or a time.
_JOINER = rf"(?:-|/|\.(?!\d\d(?!\d))| +)(?!{_DATE}|{_TIME})"
# 9 or more digits (identity, account numbers), optionally joined as above (K-92).
_LONG_NUMBER = re.compile(
    _ALONE_BEFORE
    + r"(?<!\d[./:])"  # nor a digit and a dot, slash or colon: inside a date, time or amount
    + r"(?P<letters>[^\W\d_]*)"  # letters stuck to the front, such as "id" in id123456789012
    + rf"(?!{_DATE})"  # the number does not start with a date
    + rf"(?P<number>\d(?:(?:{_JOINER})?\d){{8,}})"  # 9 or more digits, joined or not
    + _ALONE_AFTER
)


def keep_last_four_digits(text: str) -> str:
    """'98765 43210' -> '******3210'. Separators are dropped; only the last four digits stay."""
    digits = "".join(char for char in text if char.isdigit())
    return "*" * max(len(digits) - 4, 0) + digits[-4:]


def mask_text(text: str) -> str:
    """Mask phone numbers and long numbers inside free text."""
    text = _PHONE.sub(lambda match: keep_last_four_digits(match.group()), text)
    return _LONG_NUMBER.sub(
        lambda match: match["letters"] + keep_last_four_digits(match["number"]), text
    )


def is_sensitive_field(name: str) -> bool:
    lowered = name.lower()
    return any(part in lowered for part in _FULLY_MASKED_FIELDS + _PHONE_FIELDS)


def mask_value(name: str, value: Any) -> Any:
    """Mask one value stored under the field `name`; lists and dicts are masked inside.

    The result can always be stored as JSON: values of other types (UUID, date, ...)
    become text.
    """
    if isinstance(value, dict):
        return {str(key): mask_value(str(key), item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [mask_value(name, item) for item in value]
    if value is None:
        return None
    lowered = name.lower()
    if any(part in lowered for part in _FULLY_MASKED_FIELDS):
        return MASK
    if any(part in lowered for part in _PHONE_FIELDS):
        return keep_last_four_digits(str(value))
    if isinstance(value, bool | int | float):
        return value
    return mask_text(str(value))


def mask_changes(changes: dict[str, Any]) -> dict[str, Any]:
    """Mask an audit `changes` dict such as {"mobile": [old, new]} field by field."""
    return {str(name): mask_value(str(name), value) for name, value in changes.items()}


# Attributes every log record has; anything else was passed with `extra=`.
_STANDARD_RECORD_FIELDS = set(logging.LogRecord("", 0, "", 0, "", (), None).__dict__) | {
    "message",
    "asctime",
    "request_id",
}


class MaskingFilter(logging.Filter):
    """TR-SEC-15 for logs: masks the message, the `extra=` fields and the traceback of
    every record.

    Attached to the console handler in settings.LOGGING, after the request-id filter.
    Text, dict and list extra values are masked by mask_value, inside dicts and lists at
    any depth by the names of their keys. Other extra values (such as Django's `request`
    object) are left alone unless the field name is sensitive.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = mask_text(record.getMessage())
        record.args = ()
        for name, value in list(record.__dict__.items()):
            if name in _STANDARD_RECORD_FIELDS:
                continue
            if isinstance(value, str | dict | list | tuple) or is_sensitive_field(name):
                setattr(record, name, mask_value(name, value))
        # A traceback can quote values, for example a unique-constraint error naming a
        # mobile number. Formatters print `exc_text` when `exc_info` is empty, so the
        # traceback is turned into masked text once, here.
        if record.exc_info:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
            record.exc_info = None
        if record.exc_text:
            record.exc_text = mask_text(record.exc_text)
        if record.stack_info:
            record.stack_info = mask_text(record.stack_info)
        return True
