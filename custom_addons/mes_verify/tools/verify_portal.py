import json
import logging
import re
import time
import uuid
from html import unescape
from html.parser import HTMLParser
from typing import Any, Callable
from urllib.parse import parse_qs, urlencode, urlparse

import requests

from .verify_source import (
    VerifyAuthError,
    VerifyError,
    VerifyJob,
    VerifyLine,
    VerifyOuter,
    VerifyQcDetail,
    VerifyReconciliation,
    VerifyShipper,
    VerifySnapshot,
    VerifySource,
    parse_verify_moment,
    register_source,
    to_int,
)

_logger = logging.getLogger(__name__)

LOGIN_HOST = "https://verifytechnologies.azurewebsites.net"
LOGIN_PATH = "/PortalsLogin/Abellio"
PORTAL_HOST = "https://verifytechnologiesportals.azurewebsites.net"
PROD_PAGE_PATH = "/AbellioProduction/Passthrough_V2.aspx"
QC_FORMS_PATH = "/AbellioProduction/SystemForms/AbellioProductions/"
DEFAULT_QC_FORM = "OuterboxQC_V5.aspx"
QC_FORM_PATTERN = re.compile(r"^[A-Za-z0-9_]+\.aspx$")
ERROR_PAGE_PATTERNS = (
    re.compile(r"<h2>\s*<i>(.*?)</i>\s*</h2>", re.S | re.I),
    re.compile(r"<b>\s*Exception Details:\s*</b>(.*?)<br", re.S | re.I),
    re.compile(r"<title>(.*?)</title>", re.S | re.I),
)
TAG_PATTERN = re.compile(r"<[^>]+>")
ERROR_SUMMARY_LENGTH = 200
OVERLOADED_SESSION_MARK = "too many results to unpack"
SESSION_RENEW_AFTER_SECONDS = 1800
DEFAULT_CONTEXT = {"did": "AbellioProductions", "uid": "2311", "org": "Abellio", "page": PROD_PAGE_PATH}

ACTIVE_JOBS_TYPE = "ProductionScanCount_ConsumerPacks_Jobs"
INGREDIENTS_TYPE = "IngredientsAdd"
INGREDIENT_CONTEXT = "IngredientAdd_InputIngredients"
TXN_RETURN = 2
TXN_ISSUE = 4
RECONCILIATION_MARK = "reconciliation"
JOB_SNAPSHOT_TYPE = "ProductionScanCount_ConsumerPacks_Job"
ASSETS_TYPE = "Assets"
IN_PROGRESS = "in progress"

SNAPSHOT_PLANNED_OUTERS = 1
SNAPSHOT_QC_FORM = 6
SNAPSHOT_REJECTS = 8
SNAPSHOT_SHIPPERS = 9
SNAPSHOT_OUTERS = 10
SNAPSHOT_VERSION = 18
SNAPSHOT_OUTERS_PER_SHIPPER = 23
SNAPSHOT_UNITS_PER_OUTER = (33, 25)
SNAPSHOT_FOUND = 38
INGREDIENT_TXNS = 2

EDGE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36 Edg/158.0.0.0"
    ),
    "sec-ch-ua": '"Chromium";v="158", "Not.A/Brand";v="24", "Microsoft Edge";v="158"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "gzip",
}
HTML_ACCEPT = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"

QC_DETAIL_PREFIX = "DetailsMaster_ContentPlaceHolder_"
QC_DEFECT_SUFFIXES = ("_Found", "_Rejected")

OUTER_SERIAL_KEYS = (
    "OB_SN", "OuterboxSerialNumber", "OuterBoxSerialNumber", "OuterboxSerialNum", "OuterBoxSerialNum",
    "SerialNum", "SerialNumber", "OuterboxNumber", "OuterBoxNumber", "Barcode",
)
OUTER_NUMBER_KEYS = ("OuterboxNumber", "OuterBoxNumber")
SHIPPER_SERIAL_KEYS = (
    "ShipperSN", "ShipperSerialNumber", "ShipperSerialNum", "SerialNum", "SerialNumber", "ShipperNumber",
    "Barcode",
)
SHIPPER_NUMBER_KEYS = ("ShipperNumber", "ShipperNum")
SHIPPER_FALLBACK_KEYS = ("UniqueSynchId", "FormId", "RecordId")
SHIPPER_LINK_KEYS = (
    "ShipperSN", "UniqueSynchId", "ShipperUniqueSynchId", "ShipperSerialNumber", "ShipperSerialNum",
    "SerialNum", "SerialNumber", "ShipperNumber", "FormId", "RecordId", "Id",
)
OUTER_PARENT_KEYS = (
    "ShipperSN_OB", "ShipperUniqueSynchId", "ParentUniqueSynchId", "ShipperSerialNumber", "ShipperSerialNum",
    "ShipperNumber", "ShipperNum", "ShipperId", "ShipperFormId", "ParentSerialNum", "ParentSerialNumber",
    "ParentNumber", "ParentId", "Context_UniqueId", "ShipperBarcode",
)
ROW_TIME_KEYS = (
    "ClientEventTicks", "DateTime", "DateTimeScanned", "ScanDateTime", "DateTimeCreated", "CreationDate",
    "DateTimeAdded", "DateAdded", "TimeStamp",
)
QC_TIME_KEYS = ("DateTime_QC", "QCDateTime", "DateTimeQC", "QCTime", "LastQCTime", "CheckedAt", "InspectionDate")
QC_STATUS_KEYS = ("FormStatus", "QCStatus", "OuterboxQCStatus", "CheckStatus", "QCResult", "InspectionStatus")
QC_EMPTY_MARKERS = {
    "", "0", "0.0", "false", "no", "n", "none", "null", "n/a", "pending", "not required", "not done",
    "not started", "open",
}
QC_NEGATIVE_KEY_TOKENS = ("required", "needed", "due", "next", "interval", "target", "limit")
QC_POSITIVE_KEY_TOKENS = ("qc", "defect", "reject", "found", "checkstatus", "inspect", "formstatus")


class HiddenInputParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.fields = {}

    def handle_starttag(self, tag, attrs):
        if tag.lower() != "input":
            return
        attributes = {key.lower(): (value or "") for key, value in attrs}
        if attributes.get("type", "").lower() == "hidden" and attributes.get("name"):
            self.fields[attributes["name"]] = attributes.get("value", "")


class OuterboxQcParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.meta = {}
        self.defects = {}
        self.serial = ""
        self._capture_serial = False

    def handle_starttag(self, tag, attrs):
        tag_name = tag.lower()
        attributes = {key.lower(): (value or "") for key, value in attrs}
        control_id = attributes.get("id", "")
        if tag_name == "span" and control_id.endswith(f"{QC_DETAIL_PREFIX}lblSerialNum"):
            self._capture_serial = True
            return
        if tag_name != "input":
            return
        value = attributes.get("value", "").strip()
        if control_id.endswith("hdnCurrentFormStatus"):
            self.meta["formStatus"] = value
        elif control_id.endswith("hdnCurrentJobStatus"):
            self.meta["jobStatus"] = value
        position = control_id.find(QC_DETAIL_PREFIX)
        if position == -1:
            return
        short_id = control_id[position + len(QC_DETAIL_PREFIX):]
        if short_id in ("hdnOperator", "hdnDateTime", "hdnTotalFound", "hdnTotalRejected"):
            self.meta[short_id] = value
            return
        if not short_id.startswith("txt"):
            return
        for index, suffix in enumerate(QC_DEFECT_SUFFIXES):
            if short_id.endswith(suffix):
                name = short_id[3:-len(suffix)]
                if name.isalnum():
                    counts = self.defects.setdefault(name, [0, 0])
                    counts[index] = to_int(value, 0)
                return

    def handle_data(self, data):
        if self._capture_serial:
            self.serial += data

    def handle_endtag(self, tag):
        if tag.lower() == "span" and self._capture_serial:
            self.serial = unescape(self.serial).strip()
            self._capture_serial = False


def decode_nested(raw: Any, default: Any) -> Any:
    if raw is None or raw == "":
        return default
    if isinstance(raw, (list, dict)):
        return raw
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return default
    return default


def part(raw_parts: list[Any], index: int) -> Any:
    return raw_parts[index] if index < len(raw_parts) else None


def pick_text(row: dict[str, Any], keys: tuple[str, ...]) -> str:
    lowered = {key.lower(): value for key, value in row.items()}
    for key in keys:
        value = row.get(key)
        if value is None:
            value = lowered.get(key.lower())
        if value is not None:
            text = str(value).strip()
            if text:
                return text
    return ""


def latest_moment(row: dict[str, Any], keys: tuple[str, ...]):
    moments = [parse_verify_moment(row.get(key)) for key in keys]
    moments = [moment for moment in moments if moment]
    return max(moments) if moments else None


def has_qc_marker(row: dict[str, Any]) -> bool:
    if latest_moment(row, QC_TIME_KEYS):
        return True
    status = pick_text(row, QC_STATUS_KEYS).lower()
    if status and status not in QC_EMPTY_MARKERS:
        return True
    for key, value in row.items():
        lowered = key.lower()
        if any(token in lowered for token in QC_NEGATIVE_KEY_TOKENS):
            continue
        if not any(token in lowered for token in QC_POSITIVE_KEY_TOKENS):
            continue
        if value is None:
            continue
        if isinstance(value, bool):
            if value:
                return True
            continue
        if str(value).strip().lower() not in QC_EMPTY_MARKERS:
            return True
    return False


def build_payload(sync_type: str, arr_json: list[str], func_parms: list[str], workflow_parms: list[str],
                  group_id: str = "", work_flow_name: str = "", step_id: Any = -1,
                  start_date: Any = "", end_date: Any = "") -> dict[str, Any]:
    return {
        "strArrJson": arr_json,
        "strType": sync_type,
        "blnInitialLoad": True,
        "lngVersionId": "0",
        "strPreviousConnectionString": "",
        "strStartDate": start_date,
        "strEndDate": end_date,
        "strArrJsonFuncParms": func_parms,
        "strArrJsonFuncParms_FromWorkflow": workflow_parms,
        "strServerHandlerType": "",
        "strSynchGUID": uuid.uuid4().hex[:22],
        "strGroupID": group_id,
        "strWorkFlowName": work_flow_name,
        "strStepId": step_id,
    }


def check_sync_parts(sync_type: str, raw_parts: Any) -> list[Any]:
    if not isinstance(raw_parts, list):
        raise VerifyError(f"Unexpected DOM_Synchronise response for {sync_type}")
    if raw_parts and isinstance(raw_parts[0], str):
        first = raw_parts[0]
        if first == "NoData":
            raise VerifyAuthError(f"Verify session expired on {sync_type}")
        if "DOM_Synchronise Failed" in first:
            raise VerifyError(" ".join(first.splitlines()[:2]).strip())
    return raw_parts


def extract_jobs(parent_rows: list[dict[str, Any]], step_rows: list[dict[str, Any]]) -> list[VerifyJob]:
    parents = {to_int(row.get("JobId")): row for row in parent_rows if isinstance(row, dict) and row.get("JobId")}
    steps_by_parent = {}
    for step in step_rows:
        if isinstance(step, dict) and step.get("ParentId") not in (None, ""):
            steps_by_parent.setdefault(to_int(step.get("ParentId")), []).append(step)
    jobs = []
    for parent_id, steps in steps_by_parent.items():
        outer_step = next((step for step in steps if to_int(step.get("StepIndexInSequence")) == 1), None)
        shipper_step = next((step for step in steps
                             if str(step.get("ProgramName", "")).lower() == "shippers"
                             or to_int(step.get("StepIndexInSequence")) == 2), None)
        if not outer_step or not shipper_step:
            continue
        parent = parents.get(parent_id, outer_step)
        jobs.append(VerifyJob(
            parent_job_id=parent_id,
            line_id=str(parent.get("ExtraData3") or "").strip(),
            line_name=str(parent.get("ProductionLine") or parent.get("ExtraData1") or "").strip(),
            status=str(parent.get("JobStatusText") or "").strip(),
            order_number=str(parent.get("OrderNumber") or "").strip(),
            batch=str(parent.get("BatchNumber") or shipper_step.get("BatchNumber") or "").strip(),
            started=parse_verify_moment(parent.get("BatchTimeStarted")),
            outer_job_id=to_int(outer_step.get("JobId")),
            outer_matrix_id=to_int(outer_step.get("MatrixLinkId")),
            outer_product_id=str(outer_step.get("ProductId") or "").strip(),
            outer_product_name=str(outer_step.get("Product_Name") or "").strip(),
            shipper_job_id=to_int(shipper_step.get("JobId")),
            shipper_matrix_id=to_int(shipper_step.get("MatrixLinkId")),
            shipper_product_id=str(shipper_step.get("ProductId") or "").strip(),
            shipper_product_name=str(shipper_step.get("Product_Name") or "").strip(),
        ))
    jobs.sort(key=lambda job: job.parent_job_id, reverse=True)
    return jobs


def extract_snapshot(job: VerifyJob, raw_parts: list[Any]) -> VerifySnapshot:
    shipper_rows = [row for row in decode_nested(part(raw_parts, SNAPSHOT_SHIPPERS), []) if isinstance(row, dict)]
    outer_rows = [row for row in decode_nested(part(raw_parts, SNAPSHOT_OUTERS), []) if isinstance(row, dict)]
    shippers = []
    tokens = {}
    for row in shipper_rows:
        number = pick_text(row, SHIPPER_NUMBER_KEYS)
        serial = pick_text(row, SHIPPER_SERIAL_KEYS) or number or pick_text(row, SHIPPER_FALLBACK_KEYS)
        if not serial:
            continue
        shipper = VerifyShipper(serial=serial, number=number, moment=latest_moment(row, ROW_TIME_KEYS), raw=row)
        shippers.append(shipper)
        for key in SHIPPER_LINK_KEYS:
            value = row.get(key)
            if value is not None:
                token = str(value).strip().lower()
                if token and token != "0":
                    tokens[token] = shipper.serial
    outers = []
    for row in outer_rows:
        serial = pick_text(row, OUTER_SERIAL_KEYS)
        if not serial:
            continue
        outers.append(VerifyOuter(
            serial=serial,
            number=pick_text(row, OUTER_NUMBER_KEYS),
            shipper_serial=resolve_shipper(row, tokens),
            moment=latest_moment(row, ROW_TIME_KEYS),
            has_qc=has_qc_marker(row),
            qc_moment=latest_moment(row, QC_TIME_KEYS),
            qc_status=pick_text(row, QC_STATUS_KEYS),
            raw=row,
        ))
    units = next((to_int(part(raw_parts, index)) for index in SNAPSHOT_UNITS_PER_OUTER
                  if to_int(part(raw_parts, index))), 0)
    try:
        planned = float(str(part(raw_parts, SNAPSHOT_PLANNED_OUTERS) or 0).replace(",", "."))
    except ValueError:
        planned = 0.0
    return VerifySnapshot(
        job=job, shippers=shippers, outers=outers,
        version=str(part(raw_parts, SNAPSHOT_VERSION) or ""),
        planned_outers=planned,
        units_per_outer=units,
        outers_per_shipper=to_int(part(raw_parts, SNAPSHOT_OUTERS_PER_SHIPPER)),
        qc_form=str(part(raw_parts, SNAPSHOT_QC_FORM) or "").strip(),
        total_rejects=to_int(part(raw_parts, SNAPSHOT_REJECTS)),
        total_found=to_int(part(raw_parts, SNAPSHOT_FOUND)),
    )


def txn_moment(row: dict[str, Any]):
    return parse_verify_moment(row.get("ClientEventTicks")) or parse_verify_moment(row.get("AddedIng_DateTimeAdded"))


def extract_reconciliation(raw_parts: list[Any]) -> VerifyReconciliation:
    rows = [row for row in decode_nested(part(raw_parts, INGREDIENT_TXNS), []) if isinstance(row, dict)]
    marked = [row for row in rows if RECONCILIATION_MARK in str(row.get("AddedIng_Comment") or "").lower()]
    returns = [(txn_moment(row), row) for row in marked if to_int(row.get("AddedIng_TransactionType")) == TXN_RETURN]
    issues = [(txn_moment(row), row) for row in marked if to_int(row.get("AddedIng_TransactionType")) == TXN_ISSUE]
    returns = [item for item in returns if item[0]]
    issues = [item for item in issues if item[0]]
    last_return = max(returns, key=lambda item: item[0]) if returns else (None, {})
    first_issue = min(issues, key=lambda item: item[0]) if issues else (None, {})
    return VerifyReconciliation(
        reconciled=last_return[0],
        reconciled_by=str(last_return[1].get("AddedIng_AddedBy") or "").strip(),
        returns=len(returns),
        transferred_in=first_issue[0],
        transferred_in_by=str(first_issue[1].get("AddedIng_AddedBy") or "").strip(),
    )


def resolve_shipper(row: dict[str, Any], tokens: dict[str, str]) -> str:
    lowered = {key.lower(): value for key, value in row.items()}
    for key in OUTER_PARENT_KEYS:
        value = row.get(key)
        if value is None:
            value = lowered.get(key.lower())
        if value is None:
            continue
        token = str(value).strip()
        if not token or token == "0":
            continue
        matched = tokens.get(token.lower())
        if matched:
            return matched
        if "shippersn" in key.lower():
            return token
    for key, value in row.items():
        if value is None:
            continue
        lowered_key = key.lower()
        if "shipper" in lowered_key or "parent" in lowered_key:
            token = str(value).strip()
            if token and token != "0":
                matched = tokens.get(token.lower())
                if matched:
                    return matched
    return ""


def error_page_summary(html: str) -> str:
    text = html or ""
    for pattern in ERROR_PAGE_PATTERNS:
        match = pattern.search(text)
        if match:
            summary = " ".join(TAG_PATTERN.sub(" ", unescape(match.group(1))).split())
            if summary:
                return summary[:ERROR_SUMMARY_LENGTH]
    return " ".join(TAG_PATTERN.sub(" ", unescape(text[:2000])).split())[:ERROR_SUMMARY_LENGTH]


def extract_qc(html: str, serial: str) -> VerifyQcDetail:
    parser = OuterboxQcParser()
    parser.feed(html)
    defects = {name: (counts[0], counts[1]) for name, counts in parser.defects.items()
               if counts[0] > 0 or counts[1] > 0}
    return VerifyQcDetail(
        serial=parser.serial or serial,
        operator=parser.meta.get("hdnOperator", ""),
        checked=parse_verify_moment(parser.meta.get("hdnDateTime", "")),
        form_status=parser.meta.get("formStatus", ""),
        total_found=to_int(parser.meta.get("hdnTotalFound"), 0),
        total_rejected=to_int(parser.meta.get("hdnTotalRejected"), 0),
        defects=defects,
    )


@register_source
class VerifyPortalSource(VerifySource):
    code = "portal"
    label = "Verify Portal (unofficial, taken from browser traffic)"

    def __init__(self, login, password, state, clock):
        super().__init__(login, password, state, clock)
        self._http = requests.Session()
        self._context = dict(DEFAULT_CONTEXT)
        self._warmed = False
        self._logged_in_at = 0.0
        self._qc_pages = 0
        self._restore(state)

    def _restore(self, state):
        data = decode_nested(state, {})
        if not isinstance(data, dict) or data.get("login") != self.login:
            return
        for cookie in data.get("cookies") or []:
            try:
                self._http.cookies.set(cookie["name"], cookie["value"], domain=cookie["domain"],
                                       path=cookie.get("path") or "/")
            except (KeyError, TypeError):
                continue
        self._context.update({key: str(value) for key, value in (data.get("context") or {}).items()})
        self._warmed = bool(data.get("warmed"))
        try:
            self._logged_in_at = float(data.get("logged_in_at") or 0)
            self._qc_pages = int(data.get("qc_pages") or 0)
        except (TypeError, ValueError):
            self._logged_in_at = 0.0
            self._qc_pages = 0

    def state(self):
        cookies = [{"name": cookie.name, "value": cookie.value, "domain": cookie.domain, "path": cookie.path}
                   for cookie in self._http.cookies]
        if not cookies:
            return ""
        return json.dumps({"login": self.login, "cookies": cookies, "context": self._context,
                           "warmed": self._warmed, "logged_in_at": self._logged_in_at,
                           "qc_pages": self._qc_pages}, sort_keys=True)

    def _session_age(self):
        return time.time() - self._logged_in_at

    def _session_worn_out(self):
        return self._qc_pages > 0 or self._session_age() >= SESSION_RENEW_AFTER_SECONDS

    def _query(self):
        return urlencode({"did": self._context["did"], "uid": self._context["uid"], "org": self._context["org"]})

    def _page_url(self):
        return f"{PORTAL_HOST}{self._context['page']}?{self._query()}"

    def _portal_headers(self, referer):
        headers = dict(EDGE_HEADERS)
        headers.update({"Accept": "*/*", "Origin": PORTAL_HOST, "Referer": referer, "Sec-Fetch-Site": "same-origin"})
        return headers

    def _login(self):
        self._http.cookies.clear()
        self._warmed = False
        login_url = f"{LOGIN_HOST}{LOGIN_PATH}"
        headers = dict(EDGE_HEADERS, Accept=HTML_ACCEPT)
        response = self._http.get(login_url, headers=headers, timeout=self.clock.next_timeout())
        if "vt_alreadyrunning" in response.url.lower():
            raise VerifyAuthError("Verify login page redirected to VT_AlreadyRunning.aspx")
        parser = HiddenInputParser()
        parser.feed(response.text)
        hidden = parser.fields
        if "__VIEWSTATE" not in hidden or "__EVENTVALIDATION" not in hidden:
            raise VerifyAuthError("Verify login form has no __VIEWSTATE/__EVENTVALIDATION")
        form = {
            "__LASTFOCUS": "",
            "__EVENTTARGET": "btnLogin",
            "__EVENTARGUMENT": "",
            "__VIEWSTATE": hidden.get("__VIEWSTATE", ""),
            "__VIEWSTATEGENERATOR": hidden.get("__VIEWSTATEGENERATOR", ""),
            "__SCROLLPOSITIONX": hidden.get("__SCROLLPOSITIONX", "0"),
            "__SCROLLPOSITIONY": hidden.get("__SCROLLPOSITIONY", "0"),
            "__EVENTVALIDATION": hidden.get("__EVENTVALIDATION", ""),
            "hdnCheckingBrowserMemory": "",
            "hdnBrowserWidth": "1920",
            "txtUserName": self.login,
            "txtPassword": self.password,
        }
        post_headers = dict(EDGE_HEADERS, Accept=HTML_ACCEPT, Origin=LOGIN_HOST, Referer=login_url)
        post_headers["Content-Type"] = "application/x-www-form-urlencoded"
        response = self._http.post(login_url, data=form, headers=post_headers, timeout=self.clock.next_timeout())
        final_url = response.url.lower()
        if "passthrough_v2.aspx" not in final_url:
            if "vt_alreadyrunning" in final_url:
                raise VerifyAuthError("Verify blocked the login with VT_AlreadyRunning.aspx")
            raise VerifyAuthError("Verify login failed, check the login and password")
        parsed = urlparse(response.url)
        query = parse_qs(parsed.query)
        self._context = {
            "did": query.get("did", [DEFAULT_CONTEXT["did"]])[0],
            "uid": query.get("uid", [DEFAULT_CONTEXT["uid"]])[0],
            "org": query.get("org", [DEFAULT_CONTEXT["org"]])[0],
            "page": parsed.path or PROD_PAGE_PATH,
        }
        self._warmed = True
        self._logged_in_at = time.time()
        self._qc_pages = 0

    def _warm_up(self):
        if self._warmed:
            return
        url = self._page_url()
        headers = self._portal_headers(url)
        headers["Accept"] = HTML_ACCEPT
        response = self._http.get(url, headers=headers, timeout=self.clock.next_timeout())
        if response.status_code >= 400:
            raise VerifyAuthError(f"HTTP {response.status_code} opening the Verify production page")
        if "login" in response.url.lower():
            raise VerifyAuthError("Verify session expired")
        self._warmed = True

    def _authenticated(self, action: Callable[[], Any]) -> Any:
        if not self._http.cookies:
            self._login()
        try:
            self._warm_up()
            return action()
        except VerifyAuthError:
            self._login()
            return action()

    def _post_method(self, method: str, payload: dict[str, Any]) -> Any:
        url = f"{PORTAL_HOST}{self._context['page']}/{method}"
        headers = self._portal_headers(self._page_url())
        headers.update({
            "Content-Type": "application/json; charset=utf-8",
            "X-Requested-With": "XMLHttpRequest",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Dest": "empty",
        })
        response = self._http.post(url, data=json.dumps(payload), headers=headers,
                                   timeout=self.clock.next_timeout())
        if "login" in response.url.lower():
            raise VerifyAuthError("Verify session expired")
        if response.status_code in (401, 403):
            raise VerifyAuthError(f"HTTP {response.status_code} from Verify {method}")
        if response.status_code == 500 and "Object reference not set" in response.text[:2000]:
            raise VerifyAuthError(f"Verify session is not initialized for {method}")
        if response.status_code >= 400:
            raise VerifyError(f"HTTP {response.status_code} from Verify {method}: {response.text[:300]}")
        try:
            parsed = response.json()
        except ValueError as error:
            raise VerifyAuthError(f"Verify returned a non-JSON answer for {method}") from error
        if isinstance(parsed, dict) and "Message" in parsed and "d" not in parsed:
            raise VerifyError(f"Verify server error on {method}: {parsed.get('Message')}")
        return parsed.get("d") if isinstance(parsed, dict) else parsed

    def _sync(self, sync_type: str, payload: dict[str, Any]) -> list[Any]:
        return self._authenticated(
            lambda: check_sync_parts(sync_type, self._post_method("DOM_Synchronise", payload)))

    def _active_parts(self):
        payload = build_payload(ACTIVE_JOBS_TYPE, ["[]"] * 6, ["[]"], ["[]"])
        return self._sync(ACTIVE_JOBS_TYPE, payload)

    def _snapshot_parts(self, job: VerifyJob):
        csv = (f"{job.shipper_job_id},{job.shipper_matrix_id},{job.batch},"
               f"{job.outer_matrix_id},{job.parent_job_id},{job.outer_job_id}")
        payload = build_payload(JOB_SNAPSHOT_TYPE, [], [csv], ["[]"], group_id=str(job.shipper_job_id))
        return self._sync(JOB_SNAPSHOT_TYPE, payload)

    def lines(self):
        payload = build_payload(ASSETS_TYPE, [], ["[]"], ["[]"], work_flow_name=f"Get{ASSETS_TYPE}Full", step_id="1")
        raw_parts = self._sync(ASSETS_TYPE, payload)
        items = decode_nested(part(raw_parts, 0), [])
        keys = decode_nested(part(raw_parts, 1), [])
        lines = []
        seen = set()
        for item in items if isinstance(items, list) else []:
            row = item if isinstance(item, dict) else dict(zip(keys, item)) if isinstance(item, list) else {}
            line_id = str(row.get("ItemId") or "").strip()
            if not line_id or to_int(line_id, 0) <= 0 or line_id in seen:
                continue
            seen.add(line_id)
            lines.append(VerifyLine(line_id=line_id, name=str(row.get("ItemName") or "").strip(),
                                    category=str(row.get("CategoryName") or "").strip()))
        return lines

    def active_jobs(self):
        raw_parts = self._active_parts()
        parent_rows = decode_nested(part(raw_parts, 0), [])
        step_rows = decode_nested(part(raw_parts, 1), [])
        jobs = extract_jobs(parent_rows if isinstance(parent_rows, list) else [],
                            step_rows if isinstance(step_rows, list) else [])
        return [job for job in jobs if job.status.lower() == IN_PROGRESS]

    def job_snapshot(self, job):
        return extract_snapshot(job, self._snapshot_parts(job))

    def outer_qc(self, serial, matrix_id, form=""):
        page = form if QC_FORM_PATTERN.match(form or "") else DEFAULT_QC_FORM

        def fetch():
            query = urlencode({'SerialNum': serial, 'JobStepMatrixId': str(matrix_id)})
            url = f"{PORTAL_HOST}{QC_FORMS_PATH}{page}?{query}"
            headers = self._portal_headers(self._page_url())
            headers.update({"Accept": HTML_ACCEPT, "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"})
            response = self._http.get(url, headers=headers, timeout=self.clock.next_timeout())
            if "login" in response.url.lower() or response.status_code in (401, 403):
                raise VerifyAuthError("Verify session expired")
            if response.status_code == 500 and "Object reference not set" in response.text[:2000]:
                raise VerifyAuthError("Verify session is not initialized for the QC page")
            if (response.status_code == 500 and OVERLOADED_SESSION_MARK in response.text
                    and self._session_worn_out()):
                _logger.warning("Verify session overloaded after %s QC pages in %s, logging in again",
                                self._qc_pages,
                                f"{self._session_age() / 60:.0f} minutes" if self._logged_in_at else "an older session")
                raise VerifyAuthError("Verify session is overloaded on the QC page")
            if response.status_code >= 400:
                summary = error_page_summary(response.text)
                raise VerifyError(f"HTTP {response.status_code} from the Verify QC page {page}"
                                  + (f": {summary}" if summary else ""))
            detail = extract_qc(response.text, serial)
            self._qc_pages += 1
            return detail

        return self._authenticated(fetch)

    def job_reconciliation(self, job):
        workflow = json.dumps([{
            "IngredientContext": INGREDIENT_CONTEXT,
            "FilterForJobId": str(job.parent_job_id),
            "FilterForJobStepId": str(job.outer_job_id),
            "NotParent": "NotParent",
        }])
        payload = build_payload(INGREDIENTS_TYPE, ["[]"], ["[]"], [workflow])
        return extract_reconciliation(self._sync(INGREDIENTS_TYPE, payload))

    def raw_active_jobs(self):
        return self._active_parts()

    def raw_job_snapshot(self, job):
        return self._snapshot_parts(job)
