import re
from dataclasses import dataclass
from datetime import date

BATCH_PATTERN = re.compile(r'^(\d{2})(\d{2})(\d{2})-(\d{3})-([0-9A-Z]*?)([0-9A-Z])(\d)-(\d+)$')
CENTURY = 2000
LETTER_BASE = 10


@dataclass(frozen=True)
class VerifyBatch:
    day: date
    line: int
    shift: int
    job: int


def line_number(code: str) -> int:
    return int(code) if code.isdigit() else LETTER_BASE + ord(code) - ord('A')


def parse_batch(text: str | None) -> VerifyBatch | None:
    match = BATCH_PATTERN.match((text or '').strip().upper())
    if not match:
        return None
    month, day, year = (int(match.group(index)) for index in (1, 2, 3))
    try:
        created = date(CENTURY + year, month, day)
    except ValueError:
        return None
    return VerifyBatch(day=created, line=line_number(match.group(6)), shift=int(match.group(7)),
                       job=int(match.group(8)))
