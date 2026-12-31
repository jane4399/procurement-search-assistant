"""Bounded, deterministic extraction of *claims* from untrusted supplier mail.

This module has no network or database access. It does not follow links, run
macros/formulas, resolve purchase orders, or infer inventory from an invoice.
Callers must retain provenance, resolve vendors, and review uncertain claims
before promoting them into procurement evidence.
"""
from __future__ import annotations

import csv
from datetime import date, datetime
from html.parser import HTMLParser
from io import BytesIO, StringIO
import math
from pathlib import PurePath
import re
from zipfile import BadZipFile, ZIP_DEFLATED, ZIP_STORED, ZipFile
import zlib

import openpyxl

from .normalization import normalize_impa, normalize_unit

MAX_BODY_CHARS = 200_000
MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024
MAX_UNCOMPRESSED_BYTES = 30 * 1024 * 1024
MAX_ZIP_ENTRIES = 1000
MAX_ENTRY_BYTES = 10 * 1024 * 1024
MAX_SHEETS = 12
MAX_ROWS = 5000
MAX_COLUMNS = 40
MAX_CELLS = 100_000
MAX_CELL_CHARS = 4096

_IMPA = re.compile(r"\bIMPA(?:\s+(?:code|no\.?|number))?\s*(?:[:#-]\s*)?(\d{6}|\d{2}[ -]\d{2}[ -]\d{2})(?![A-Za-z0-9])", re.I)
_ORDER_REFERENCE = re.compile(r"\b(?:UPO|USO|P\.?O\.?|purchase order|sales order)\s*(?:(?:no\.?|number|#)\s*)?(?:[-:#]\s*)?\d+\b", re.I)
_DESCRIPTION = re.compile(r"^(?:product(?:\s+(?:name|description))?|item\s+(?:name|description)|description)\s*:\s*(.+)", re.I)
_NUMBER = r"(?:\d+(?:,\d{3})*(?:\.\d+)?)"
_CURRENCIES = r"USD|EUR|GBP|CAD|AUD|CNY|RMB|SGD|JPY|HKD"
_UNITS = r"EA|EACH|PCS?|PIECES?|CS|CASES?|PK|PACKS?|BX|BOX(?:ES)?|CTN|KG|LB|L|LTR|M|FT|SET|PAIR|PR|DZ"

_HEADER_ALIASES = {
    "product_description": {"description", "product description", "item description", "product", "product name", "item name"},
    "impa_code": {"impa", "impa code", "impa no", "impa number"},
    "status": {"status", "availability", "stock status", "inventory status"},
    "actual_price": {"unit price", "price", "price per unit", "unit cost"},
    "currency": {"currency", "currency code", "curr"},
    "unit": {"unit", "uom", "u o m", "unit of measure"},
    "quantity": {"qty", "quantity", "quoted quantity"},
    "restock": {"restock", "restock date", "restocking date", "restocking", "expected restock date", "back in stock date"},
}
_HEADER_LOOKUP = {alias: key for key, aliases in _HEADER_ALIASES.items() for alias in aliases}


def _empty(issue: str) -> dict:
    return {"observations": [], "issues": [issue]}


def _header(value: object) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", str(value or "").casefold()).split())


def _text(value: object) -> str:
    return str(value).strip() if value is not None else ""


def _number(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    token = _text(value)
    if not re.fullmatch(_NUMBER, token):
        return None
    number = float(token.replace(",", ""))
    return number if math.isfinite(number) and number >= 0 else None


def _identity(description: object, impa: object, issues: list[str]) -> tuple[str | None, str | None]:
    description = _text(description)
    # A labelled description still cannot turn a PO, USO or item-number-only
    # reference into a physical product. AX resolution is deliberately absent.
    if (not re.search(r"[A-Za-z\u3400-\u9fff]", description)
            or re.fullmatch(r"IMPA(?:\s+(?:code|no\.?|number))?[\s:#\d-]*", description, re.I)
            or re.fullmatch(r"(?:(?:U?PO|USO|SO|ITEM|ORDER)\s*(?:(?:NO\.?|NUMBER|#)\s*)?(?:[-:#]\s*)?\d+[\s,;/]*)+", description, re.I)):
        description = ""
    if _ORDER_REFERENCE.search(description):
        # Even a "Product:" label cannot establish the contents of UPO-123.
        # This deliberately prefers skipping mixed order prose to guessing a
        # noun phrase. A separate, valid IMPA code can still identify the item.
        description = ""
        issues.append("Order-reference prose is not a product description")
    code = normalize_impa(impa) if len(_text(impa)) <= 100 else ""
    if _text(impa) and not code:
        issues.append("Invalid IMPA code; exactly six digits are required")
    return description or None, code or None


_STOCK_PATTERNS = {
    "Doesn’t carry": r"\b(?:don'?t|do not|doesn'?t|does not|never|no longer)\s+(?:normally\s+)?(?:stock|carry|sell|supply)\b"
                     r"|\b(?:not|no longer) (?:stocked|carried|sold)\b|\bdiscontinued\b|\bnon[- ]stock(?:ed)? item\b",
    "Out of stock": r"\bout[- ]of[- ]stock\b|\boos\b|\b(?:temporarily|currently) unavailable\b"
                    r"|\bback[- ]?order(?:ed)?\b"
                    r"|\b(?:sold out|no stock|zero stock|stock depleted)\b",
    "Can source": r"\b(?:can|able to)\s+(?:special[- ]?)?source\b|\bspecial[- ]order(?: available)?\b",
    "Has it / Quoted": r"\b(?:in stock|available now|stock available)\b",
}
_UNCERTAIN = re.compile(
    r"\?|\b(?:may|might|maybe|possibly|perhaps|could|should|if|whether|unsure|unconfirmed|"
    r"subject to|please (?:check|confirm)|expect(?:ed)?|likely|tentative|pending confirmation|"
    r"not sure|(?:cannot|can'?t|unable to) confirm)\b", re.I)
_NEGATIVE_INVENTORY = re.compile(
    r"\b(?:(?:not|no longer) (?:currently )?in stock|no stock available|"
    r"(?:don'?t|do not|doesn'?t|does not) (?:currently )?have (?:it |this |any |these )?(?:in )?stock)\b")


def _status(text: str, issues: list[str]) -> str | None:
    matches = set()
    text = text.casefold().replace("’", "'")
    for clause in re.split(r"[;\n]|\.\s+|\bbut\b", text):
        # Strip future inventory wording before matching the nested "in stock".
        # A tentative restock should not erase a separate explicit stockout.
        clause = re.split(r"\b(?:(?:expected|estimated|tentative) )?(?:restock(?:ing)?|back in stock)\b", clause, maxsplit=1)[0]
        if re.search(r"\b(?:not|never|no longer)\s+(?:out[- ]of[- ]stock|oos|back[- ]?order(?:ed)?|discontinued|available now|able to source)\b", clause):
            issues.append("Negated stock wording requires manual review")
            return None
        # Mask only the negated phrase, leaving any contradictory claim intact.
        clause = _NEGATIVE_INVENTORY.sub("out of stock", clause)
        if "in stock" in clause and re.search(r"\b(?:don'?t|do not|doesn'?t|does not|never)\s+have\b", clause):
            issues.append("Negated stock wording requires manual review")
            return None
        claims = {status for status, pattern in _STOCK_PATTERNS.items() if re.search(pattern, clause)}
        if not claims:
            continue
        if _UNCERTAIN.search(clause) or re.search(r"\b(?:will be|was|were|previously|tomorrow|next week|due)\b", clause):
            issues.append("Question, conditional or non-current stock wording; verify availability")
            return None
        if "Doesn’t carry" in claims and re.search(r"\b(?:temporarily|currently|at the moment|right now)\b", clause):
            issues.append("Temporary wording does not establish a permanent non-carry decision")
            return None
        matches.update(claims)
    if len(matches) > 1:
        issues.append("Conflicting stock claims; manual review required")
        return None
    return next(iter(matches), None)


def _restock(value: object, issues: list[str]) -> tuple[str | None, str | None]:
    raw = _text(value)
    if not raw:
        return None, None
    if isinstance(value, (datetime, date)):
        return value.date().isoformat() if isinstance(value, datetime) else value.isoformat(), raw
    parsed = None
    dates = re.findall(r"(?<!\d)(\d{4}-\d{2}-\d{2})(?!\d)", raw)
    month_pattern = r"\b([A-Za-z]{3,9}\s+\d{1,2},?\s+\d{4}|\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4})\b"
    named_dates = re.findall(month_pattern, raw)
    if len(set(dates + named_dates)) > 1:
        issues.append("Multiple restock dates; no single date inferred")
        return None, raw
    iso = re.search(r"(?<!\d)(\d{4}-\d{2}-\d{2})(?!\d)", raw)
    if iso:
        try:
            parsed = date.fromisoformat(iso.group(1)).isoformat()
        except ValueError:
            pass
    else:
        # No current-year assumption and no locale-dependent 10/11/2026 guess.
        if named_dates:
            for fmt in ("%B %d %Y", "%b %d %Y", "%d %B %Y", "%d %b %Y"):
                try:
                    parsed = datetime.strptime(named_dates[0].replace(",", ""), fmt).date().isoformat()
                    break
                except ValueError:
                    continue
    if not parsed:
        issues.append("Restock date is unknown or ambiguous; original text retained")
    if re.search(r"\b(?:possibly|maybe|tentative|estimated|estimate|expected|hopefully|around)\b|\?", raw, re.I):
        issues.append("Restock date is tentative, not a delivery commitment")
    return parsed, raw


def _price(value: object, currency: object, unit: object, issues: list[str]) -> tuple[float | None, str | None, str | None]:
    raw = _text(value)
    parsed_currency = _text(currency).upper() or None
    if parsed_currency == "RMB":
        parsed_currency = "CNY"
    if parsed_currency and not re.fullmatch(_CURRENCIES, parsed_currency):
        issues.append("Unrecognized currency; no currency inferred")
        parsed_currency = None
    explicit_currency = re.search(rf"(?<![A-Za-z])({_CURRENCIES})(?![A-Za-z])", raw, re.I)
    if explicit_currency:
        in_price = explicit_currency.group(1).upper().replace("RMB", "CNY")
        if parsed_currency and parsed_currency != in_price:
            issues.append("Conflicting currencies; price requires review")
            parsed_currency = None
        else:
            parsed_currency = in_price
    unit = _text(unit)
    unit_match = re.search(rf"(?:/\s*|\bper\s+)({_UNITS})\b", raw, re.I)
    if unit_match:
        in_price_unit = normalize_unit(unit_match.group(1)).upper()
        if unit and normalize_unit(unit).upper() != in_price_unit:
            issues.append("Conflicting price units; unit requires review")
            unit = ""
        else:
            unit = in_price_unit
    normalized_unit = normalize_unit(unit).upper() if unit and len(unit) <= 50 else None
    cleaned = re.sub(rf"(?<![A-Za-z])(?:{_CURRENCIES})(?![A-Za-z])|[$€£¥]", "", raw, flags=re.I)
    cleaned = re.sub(rf"(?:/\s*|\bper\s+)({_UNITS})\b", "", cleaned, flags=re.I).strip()
    amount = _number(cleaned)
    if raw and amount is None:
        issues.append("Ambiguous price; no amount inferred")
    if amount is not None and not parsed_currency:
        issues.append("Price currency is unknown")
    if amount is not None and not normalized_unit:
        issues.append("Price unit or packaging basis is unknown")
    return amount, parsed_currency, normalized_unit


def _observation(fields: dict, locator: str, evidence: str, issues: list[str] | None = None) -> dict | None:
    issues = list(issues or [])
    description, code = _identity(fields.get("product_description"), fields.get("impa_code"), issues)
    if not description and not code:
        return None
    result = _status(_text(fields.get("status")), issues)
    price, currency, unit = _price(fields.get("actual_price"), fields.get("currency"), fields.get("unit"), issues)
    restock_date, restock_text = _restock(fields.get("restock"), issues)
    quantity = _number(fields.get("quantity"))
    if _text(fields.get("quantity")) and quantity is None:
        issues.append("Ambiguous quantity; no quantity inferred")
    if result is None and price is None and not restock_text:
        issues.append("No explicit stock, price or restock claim")
    return {
        "product_description": description, "impa_code": code, "result": result,
        "actual_price": price, "currency": currency, "unit": unit, "quantity": quantity,
        "restock_date": restock_date, "restock_text": restock_text,
        "source_locator": locator, "evidence_text": evidence[:16_000],
        "confidence": "review" if issues else "high", "issues": issues,
    }


class _MailHTML(HTMLParser):
    """Convert visible text only; ignore quoted replies, scripts and styles."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.hidden: list[str] = []
        self.stopped = False

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if "divrplyfwdmsg" in attributes.get("id", "").casefold():
            self.stopped = True
        classes = attributes.get("class", "").casefold()
        if tag in {"script", "style", "blockquote"} or "gmail_quote" in classes:
            self.hidden.append(tag)
        elif self.hidden and tag == self.hidden[-1]:
            self.hidden.append(tag)
        if tag in {"br", "p", "div", "tr", "li"} and not self.hidden:
            self.parts.append("\n")
        if tag in {"td", "th"} and not self.hidden:
            self.parts.append(" ; ")

    def handle_endtag(self, tag):
        if self.hidden and tag == self.hidden[-1]:
            self.hidden.pop()
        if tag in {"p", "div", "tr", "li"} and not self.hidden:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden and not self.stopped:
            self.parts.append(data)


def _visible_body(body: str, content_type: str) -> str:
    if "html" in content_type.casefold():
        parser = _MailHTML()
        parser.feed(body)
        body = "".join(parser.parts)
    kept = []
    for line in body.splitlines():
        stripped = line.strip()
        if (re.match(r"^(?:-{2,}\s*(?:original|forwarded) message|On .+wrote:|From:\s|Sent:\s)", stripped, re.I)
                or stripped in {"--", "-- "}
                or re.fullmatch(r"(?:best|kind)?\s*regards[,!]?|sincerely[,!]?|best wishes[,!]?,?", stripped, re.I)):
            break
        if not stripped.startswith(">"):
            kept.append(line)
    return "\n".join(kept)


_PRICE_LABEL = re.compile(r"\b(?:unit price|price|unit cost)\s*[:=]\s*(.+)", re.I)
_MONEY = re.compile(
    rf"\b(?:{_CURRENCIES})\s*(?:[$€£¥]\s*)?{_NUMBER}(?!\d|[.,]\d)"
    rf"(?:\s*(?:/\s*|per\s+)(?:{_UNITS})\b)?", re.I)
_OLD_PRICE = re.compile(r"\b(?:old|was|former(?:ly)?|previous(?:ly)?|prior|original(?:ly)?|from|last)\b", re.I)
_NEW_PRICE = re.compile(r"\b(?:now|new|current(?:ly)?|updated|revised|instead)\b", re.I)
_PRICE_RANGE = re.compile(r"\s*(?:[-–]|to\b|or\b)\s*(?:[$€£¥]\s*)?\d", re.I)


def _body_price(segments: list[str], issues: list[str]) -> str | None:
    """Use explicit temporal labels, never amount size or order of appearance."""
    quotes = []
    for segment in segments:
        label = _PRICE_LABEL.search(segment)
        amounts = list(_MONEY.finditer(segment))
        if label and not amounts:
            amounts = [label]  # retain a price even when the currency is missing
        uncertain = _UNCERTAIN.search(segment)
        start = 0
        for match in amounts:
            context = segment[start:match.start()]
            amount = match.group(1) if match is label else match.group()
            start = match.end()
            if uncertain or re.search(r"\b(?:estimated|approximate|proposed|total|freight|shipping)\b", context, re.I):
                issues.append("Tentative or non-unit pricing requires manual review")
                return None
            if _PRICE_RANGE.match(segment, start):
                issues.append("Price range or incomplete price change; no amount inferred")
                return None
            if _OLD_PRICE.search(context):
                kind = "old"
            elif _NEW_PRICE.search(context) or (quotes and quotes[-1][0] == "old" and re.fullmatch(r"\s*to\s*", context, re.I)):
                kind = "current"
            else:
                kind = "unmarked"
            quotes.append((kind, amount.strip()))
    if not quotes:
        return None
    if len(quotes) == 1:
        if quotes[0][0] == "old":
            issues.append("Historical or starting price only; no current amount inferred")
            return None
        return quotes[0][1]
    current = [amount for kind, amount in quotes if kind == "current"]
    if len(current) == 1 and all(kind != "unmarked" for kind, _ in quotes):
        issues.append("Price changed; verify the explicitly marked current price against the earlier quote")
        return current[0]
    issues.append("Multiple prices without a unique current quote; no amount inferred")
    return None


def _body_fields(text: str, issues: list[str]) -> dict:
    fields: dict = {"status": text}
    match = _IMPA.search(text)
    if match:
        fields["impa_code"] = match.group(1)
    segments = [segment.strip() for segment in re.split(r"[;\n]", text)]
    fields["actual_price"] = _body_price(segments, issues)
    restocks = []
    for segment in segments:
        description = _DESCRIPTION.match(segment)
        if description:
            fields["product_description"] = description.group(1).strip()
        restock = re.search(r"\b(?:restock(?:ing)?|back in stock|replenishment)(?:\s+date)?\b\s*[:=-]?\s*(.*)", segment, re.I)
        if restock:
            if re.search(r"\b(?:expected|tentative|estimated|possibly|maybe|hopefully|around)\b", segment[:restock.start()], re.I):
                issues.append("Restock date is tentative, not a delivery commitment")
            restocks.append(restock.group(1).strip())
        qty = re.search(rf"\b(?:qty|quantity)\s*[:=]\s*({_NUMBER})\b", segment, re.I)
        if qty:
            fields["quantity"] = qty.group(1)
        unit = re.search(r"\b(?:unit|uom)\s*[:=]\s*([A-Za-z]+)\b", segment, re.I)
        if unit:
            fields["unit"] = unit.group(1)
        currency = re.search(rf"\bcurrency\s*[:=]\s*({_CURRENCIES})\b", segment, re.I)
        if currency:
            fields["currency"] = currency.group(1)
    fields["restock"] = "; ".join(restocks)
    return fields


def extract_message(body: str, *, content_type: str = "text") -> dict:
    """Extract explicit, locally associated item claims; do not resolve PO IDs."""
    if not isinstance(body, str) or len(body) > MAX_BODY_CHARS:
        return _empty("Email body exceeds the supported size or is not text")
    body = _visible_body(body, content_type)
    blocks: list[tuple[int, list[str]]] = []
    current: list[str] = []
    start = 0
    has_description = has_code = False
    for line_number, line in enumerate(body.splitlines(), 1):
        code = bool(_IMPA.search(line))
        description = bool(_DESCRIPTION.match(line.strip()))
        invalid_impa = not code and re.search(r"\bIMPA\b", line, re.I)
        if not code and (_ORDER_REFERENCE.search(line) or (invalid_impa and not description)):
            if current:
                blocks.append((start, current))
                current, has_description, has_code = [], False, False
            # Neither an order nor a malformed item code belongs to a prior item.
            continue
        if code or description:
            if current and ((code and has_code) or (description and (has_description or has_code))):
                blocks.append((start, current))
                current, has_description, has_code = [], False, False
            if not current:
                start = line_number
            has_code |= code
            has_description |= description
        if current or code or description:
            if not line.strip():
                blocks.append((start, current))
                current, has_description, has_code = [], False, False
            else:
                current.append(line)
    if current:
        blocks.append((start, current))
    observations, issues = [], []
    for start, lines in blocks:
        evidence = "\n".join(lines)
        local_issues = []
        if len({normalize_impa(code) for code in _IMPA.findall(evidence)}) > 1:
            issues.append(f"body:line:{start}: skipped; multiple IMPA codes in one claim require manual review")
            continue
        if sum(bool(_DESCRIPTION.match(part.strip())) for part in re.split(r"[;\n]", evidence)) > 1:
            issues.append(f"body:line:{start}: skipped; multiple product descriptions require manual review")
            continue
        if not _IMPA.search(evidence) and re.search(r"\bIMPA\b", evidence, re.I):
            local_issues.append("Invalid IMPA code; exactly six digits are required")
        fields = _body_fields(evidence, local_issues)
        observation = _observation(fields, f"body:line:{start}", evidence, local_issues)
        if observation:
            observations.append(observation)
    if not observations:
        issues.append("Skipped: no explicit product description or valid IMPA code; PO references are not resolved")
    return {"observations": observations, "issues": issues}


def _validate_zip(data: bytes) -> None:
    with ZipFile(BytesIO(data)) as archive:
        entries = archive.infolist()
        if len(entries) > MAX_ZIP_ENTRIES or sum(i.file_size for i in entries) > MAX_UNCOMPRESSED_BYTES:
            raise ValueError("Workbook ZIP exceeds safe expanded size")
        names = {item.filename.casefold() for item in entries}
        if "xl/workbook.xml" not in names or len(names) != len(entries):
            raise ValueError("Not a supported XLSX workbook or duplicate ZIP members")
        if any("vbaproject" in name or "xl/externallinks/" in name or name.endswith(".bin") for name in names):
            raise ValueError("Macro, embedded binary or external-link workbooks are not supported")
        for entry in entries:
            if (entry.flag_bits & 1 or entry.compress_type not in {ZIP_DEFLATED, ZIP_STORED}
                    or entry.file_size > MAX_ENTRY_BYTES or entry.file_size > max(1, entry.compress_size) * 200):
                raise ValueError("Workbook ZIP member exceeds safety limits")
            if entry.filename.casefold().endswith((".xml", ".rels")):
                xml = archive.read(entry)
                if re.search(br"<!\s*(?:DOCTYPE|ENTITY)", xml, re.I):
                    raise ValueError("XML entities or doctypes are not supported")


def _table_rows(rows, source: str, *, worksheet: bool, budget: dict | None = None) -> dict:
    observations, issues = [], []
    mapping = None
    count = 0
    budget = budget if budget is not None else {"cells": 0}
    for row_number, row in enumerate(rows, 1):
        if row_number > MAX_ROWS or len(row) > MAX_COLUMNS:
            raise ValueError("Attachment row or column limit exceeded")
        count += len(row)
        budget["cells"] += len(row)
        if count > MAX_CELLS or budget["cells"] > MAX_CELLS:
            raise ValueError("Attachment cell limit exceeded")
        raw_values = [cell.value if worksheet else cell for cell in row]
        if any(len(_text(value)) > MAX_CELL_CHARS for value in raw_values):
            raise ValueError("Attachment cell text exceeds limit")
        if mapping is None:
            columns = {index: _HEADER_LOOKUP[_header(value)] for index, value in enumerate(raw_values) if _header(value) in _HEADER_LOOKUP}
            if {"product_description", "impa_code"} & set(columns.values()):
                if len(columns.values()) != len(set(columns.values())):
                    raise ValueError("Duplicate recognized columns require manual review")
                mapping = columns
            elif row_number >= 20:
                break
            continue
        fields, local_issues, evidence = {}, [], []
        for index, key in mapping.items():
            if index >= len(row):
                continue
            value = raw_values[index]
            if worksheet:
                cell = row[index]
                if cell.data_type == "f":
                    local_issues.append(f"Formula in {cell.coordinate} was not evaluated; cached values are not trusted")
                    value = None
                elif cell.data_type == "e":
                    local_issues.append(f"Spreadsheet error in {cell.coordinate}")
                    value = None
                elif key == "impa_code" and isinstance(value, (int, float)) and not isinstance(value, bool):
                    if math.isfinite(value) and value == int(value):
                        value = str(int(value))
                        if cell.number_format == "000000" and len(value) <= 6:
                            value = value.zfill(6)
                    else:
                        value = "invalid-numeric-impa"
            elif isinstance(value, str) and value.lstrip().startswith(("=", "@")):
                local_issues.append(f"Formula-like CSV value in column {index + 1} ignored")
                value = None
            fields[key] = value
            evidence.append(f"{key}: {_text(raw_values[index])}")
        observation = _observation(fields, f"{source}:row:{row_number}", " | ".join(evidence), local_issues)
        if observation:
            observations.append(observation)
        elif any(_text(v) for v in raw_values):
            issues.append(f"{source}:row:{row_number}: skipped; no explicit product identity or valid IMPA")
    if mapping is None:
        issues.append(f"{source}: no recognized description or IMPA header; generic item codes are not assumed to be IMPA")
    return {"observations": observations, "issues": issues}


def extract_attachment(data: bytes, filename: str) -> dict:
    """Read bounded XLSX/UTF-8 CSV/TSV; filenames are never disk paths."""
    if not isinstance(data, bytes) or not data or len(data) > MAX_ATTACHMENT_BYTES:
        return _empty("Attachment is empty or exceeds the size limit")
    extension = PurePath(filename).suffix.casefold()
    try:
        if extension in {".csv", ".tsv"}:
            text = data.decode("utf-8-sig")
            return _table_rows(csv.reader(StringIO(text), delimiter="\t" if extension == ".tsv" else ","), f"attachment:{PurePath(filename).name}", worksheet=False)
        if extension != ".xlsx":
            return _empty("Unsupported attachment type; only .xlsx and UTF-8 .csv/.tsv are supported (.xls/.xlsm require manual review)")
        _validate_zip(data)
        workbook = openpyxl.load_workbook(BytesIO(data), read_only=True, data_only=False, keep_links=False)
        try:
            if len(workbook.worksheets) > MAX_SHEETS:
                raise ValueError("Workbook sheet limit exceeded")
            observations, issues = [], []
            cells = 0
            budget = {"cells": 0}
            for sheet in workbook.worksheets:
                if (sheet.max_row or 0) > MAX_ROWS or (sheet.max_column or 0) > MAX_COLUMNS:
                    raise ValueError("Workbook worksheet dimensions exceed limits")
                cells += (sheet.max_row or 0) * (sheet.max_column or 0)
                if cells > MAX_CELLS:
                    raise ValueError("Workbook total cell limit exceeded")
                if sheet.sheet_state != "visible":
                    issues.append(f"Hidden worksheet {sheet.title!r} skipped")
                    continue
                # reset_dimensions ensures malformed XML cannot use a false
                # small dimension declaration to hide rows from validation.
                sheet.reset_dimensions()
                parsed = _table_rows(sheet.iter_rows(), f"attachment:{PurePath(filename).name}:sheet:{sheet.title}", worksheet=True, budget=budget)
                observations.extend(parsed["observations"])
                issues.extend(parsed["issues"])
            return {"observations": observations, "issues": issues}
        finally:
            workbook.close()
    except (ValueError, BadZipFile, UnicodeError, csv.Error, OSError, KeyError, IndexError, TypeError, OverflowError, SyntaxError, zlib.error) as exc:
        # Do not echo raw XML or vendor data in operational error messages.
        return _empty(f"Attachment could not be safely parsed ({type(exc).__name__}); manual review required")
