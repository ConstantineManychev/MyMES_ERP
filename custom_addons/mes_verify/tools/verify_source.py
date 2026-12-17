import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

DOTNET_EPOCH_TICKS = 621355968000000000
DOTNET_TICKS_PER_MICROSECOND = 10
DOTNET_ZERO = datetime(1, 1, 1)
MIN_CALL_SECONDS = 5

VERIFY_DATE_FORMATS = (
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y/%m/%d:%H:%M:%S",
    "%Y/%m/%d %H:%M:%S",
    "%Y/%m/%d %H:%M",
    "%d/%m/%Y %H:%M:%S",
    "%d/%m/%Y %H:%M",
    "%d.%m.%Y %H:%M:%S",
    "%d.%m.%Y %H:%M",
    "%d/%m/%Y",
    "%d.%m.%Y",
    "%Y-%m-%d",
    "%Y/%m/%d",
)


class VerifyError(Exception):
    pass


class VerifyAuthError(VerifyError):
    pass


class VerifyOutOfTime(VerifyError):
    pass


@dataclass(frozen=True)
class VerifyLine:
    line_id: str
    name: str
    category: str = ""


@dataclass(frozen=True)
class VerifyJob:
    parent_job_id: int
    line_id: str = ""
    line_name: str = ""
    status: str = ""
    order_number: str = ""
    batch: str = ""
    started: datetime | None = None
    outer_job_id: int = 0
    outer_matrix_id: int = 0
    outer_product_id: str = ""
    outer_product_name: str = ""
    shipper_job_id: int = 0
    shipper_matrix_id: int = 0
    shipper_product_id: str = ""
    shipper_product_name: str = ""


@dataclass(frozen=True)
class VerifyShipper:
    serial: str
    number: str = ""
    moment: datetime | None = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class VerifyOuter:
    serial: str
    number: str = ""
    shipper_serial: str = ""
    moment: datetime | None = None
    has_qc: bool = False
    qc_moment: datetime | None = None
    qc_status: str = ""
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class VerifySnapshot:
    job: VerifyJob
    shippers: list[VerifyShipper]
    outers: list[VerifyOuter]
    version: str = ""
    planned_outers: float = 0.0
    units_per_outer: int = 0
    outers_per_shipper: int = 0
    qc_form: str = ""
    total_rejects: int = 0
    total_found: int = 0


@dataclass(frozen=True)
class VerifyReconciliation:
    reconciled: datetime | None = None
    reconciled_by: str = ""
    returns: int = 0
    transferred_in: datetime | None = None
    transferred_in_by: str = ""


@dataclass(frozen=True)
class VerifyQcDetail:
    serial: str
    operator: str = ""
    checked: datetime | None = None
    form_status: str = ""
    total_found: int = 0
    total_rejected: int = 0
    defects: dict[str, tuple[int, int]] = field(default_factory=dict)


def to_int(value: Any, default: int = 0) -> int:
    try:
        if isinstance(value, str):
            cleaned = value.strip().replace(",", ".")
            return int(float(cleaned)) if cleaned else default
        return int(float(value))
    except (TypeError, ValueError):
        return default


def parse_verify_moment(value: Any) -> datetime | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.isdigit() and len(text) >= 17:
        ticks = int(text)
        if ticks <= DOTNET_EPOCH_TICKS:
            return None
        return DOTNET_ZERO + timedelta(microseconds=ticks // DOTNET_TICKS_PER_MICROSECOND)
    candidate = text.replace("Z", "").split(".")[0]
    for pattern in VERIFY_DATE_FORMATS:
        try:
            moment = datetime.strptime(candidate, pattern)
        except ValueError:
            continue
        return moment if moment.year > 1900 else None
    return None


class CallClock:
    def __init__(self, timeout: int, deadline: float):
        self.timeout = timeout
        self.deadline = deadline

    def left(self) -> float:
        return self.deadline - time.monotonic()

    def next_timeout(self) -> float:
        allowed = min(float(self.timeout), self.left() - 2.0)
        if allowed < MIN_CALL_SECONDS:
            raise VerifyOutOfTime("No time left in this sync run")
        return allowed


class VerifySource:
    code = ""
    label = ""

    def __init__(self, login: str, password: str, state: str, clock: CallClock):
        self.login = login
        self.password = password
        self.clock = clock

    def state(self) -> str:
        return ""

    def lines(self) -> list[VerifyLine]:
        raise NotImplementedError

    def active_jobs(self) -> list[VerifyJob]:
        raise NotImplementedError

    def job_snapshot(self, job: VerifyJob) -> VerifySnapshot:
        raise NotImplementedError

    def outer_qc(self, serial: str, matrix_id: int, form: str = "") -> VerifyQcDetail:
        raise NotImplementedError

    def job_reconciliation(self, job: VerifyJob) -> VerifyReconciliation:
        raise NotImplementedError

    def raw_active_jobs(self) -> Any:
        raise NotImplementedError

    def raw_job_snapshot(self, job: VerifyJob) -> Any:
        raise NotImplementedError


SOURCES: dict[str, type[VerifySource]] = {}


def register_source(source_class: type[VerifySource]) -> type[VerifySource]:
    SOURCES[source_class.code] = source_class
    return source_class


def source_selection() -> list[tuple[str, str]]:
    return [(code, source_class.label) for code, source_class in SOURCES.items()]


def make_source(code: str, login: str, password: str, state: str, clock: CallClock) -> VerifySource:
    source_class = SOURCES.get(code)
    if not source_class:
        raise VerifyError(f"Unknown Verify sync method: {code}")
    return source_class(login, password, state, clock)
