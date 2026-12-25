"""Bulk job upload for employers.

The employer is shown the list of fields below (BULK_FIELDS) before uploading. They prepare their jobs in any of:
  * Excel (.xlsx)  - one job per row, field names as column headers (template download available)
  * CSV (.csv)     - same columns as the Excel template
  * Word (.docx)   - either a table with the field names as the header row, or "Field name: value" lines
  * PDF (.pdf)     - "Field name: value" lines (e.g. the Word template exported to PDF)
  * Text (.txt)    - "Field name: value" lines

Every job is normalised and validated by normalize_job(); the same function runs again on the server when the
employer confirms, so values edited in the browser are never trusted. Jobs with problems are returned with an
"issues" list so the employer can fix them in the preview before paying.
"""
import csv
import io
import re
import zipfile
from datetime import date, datetime, timedelta
from xml.etree import ElementTree as ET

import openpyxl
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

import au_time
import data
import price_plans

MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_UNPACKED_BYTES = 40 * 1024 * 1024
MAX_COLUMNS = 60
MAX_FIELD_CHARS = 8000
ALLOWED_EXTENSIONS = (".xlsx", ".csv", ".docx", ".pdf", ".txt")

# (label shown to employers, key, required, example, help / allowed values)
BULK_FIELDS = [
    ("Job Title", "title", True, "Senior Python Engineer", "Up to 120 characters."),
    ("Job Description", "description", True, "Build and run our cloud hiring platform with a friendly team.",
     "What the role is about."),
    ("Location", "location", True, "Sydney, NSW, Australia", "City, State, Country."),
    ("Industry", "industry", True, "Technology", "One of: " + ", ".join(data.INDUSTRIES)),
    ("Job Type", "type", True, "Full-time", "One of: " + ", ".join(data.JOB_TYPES)),
    ("Work Mode", "mode", True, "Hybrid", "One of: " + ", ".join(data.WORK_MODES)),
    ("Salary Min", "salary_min", True, "120000", "Yearly amount, numbers only (AUD unless stated in the ad)."),
    ("Salary Max", "salary_max", True, "150000", "Yearly amount, numbers only."),
    ("Experience Level", "experience", False, "3-5 years", "One of: " + ", ".join(data.EXPERIENCE_LEVELS)),
    ("Closing Date", "closing_date", False, (date.today() + timedelta(days=30)).isoformat(),
     "YYYY-MM-DD or DD/MM/YYYY. Not later than the paid days (30). Empty: the job stays online for all paid days."),
    ("Key Skills", "skills", False, "Python, Flask, PostgreSQL", "Comma separated, up to 8."),
    ("Responsibilities", "responsibilities", True, "Design APIs, Review code", "Comma separated, up to 10."),
    ("Requirements", "requirements", True, "3+ years Python, SQL", "Comma separated, up to 10."),
    ("Benefits", "benefits", False, "Flexible hours, Learning budget", "Comma separated."),
]
REQUIRED_KEYS = [f[1] for f in BULK_FIELDS if f[2]]
LABELS = {f[1]: f[0] for f in BULK_FIELDS}

# Other names people commonly use for the same field (all compared after _norm()).
ALIASES = {
    "title": ["job title", "title", "position", "position title", "role", "role title", "job name", "job"],
    "description": ["job description", "description", "about role description", "about role", "about the role",
                    "role description", "summary", "details"],
    "location": ["location", "job location", "city", "place", "work location"],
    "industry": ["industry", "category", "sector", "job category"],
    "type": ["job type", "employment type", "type", "contract type"],
    "mode": ["work mode", "workplace", "workplace type", "mode", "work arrangement", "remote onsite"],
    "salary_min": ["salary min", "min salary", "minimum salary", "salary minimum", "salary from", "pay min"],
    "salary_max": ["salary max", "max salary", "maximum salary", "salary maximum", "salary to", "pay max"],
    "experience": ["experience level", "experience", "seniority", "level"],
    "closing_date": ["closing date", "close date", "deadline", "apply by", "application deadline", "closes"],
    "skills": ["key skills", "skills", "skills tags", "tags", "skill set"],
    "responsibilities": ["responsibilities", "duties", "key responsibilities"],
    "requirements": ["requirements", "qualifications", "key requirements"],
    "benefits": ["benefits", "perks"],
}


# ------------------------------------------------------------------ helpers --
def _norm(text):
    text = re.sub(r"\([^()]*\)", " ", str(text or "")[:200].lower())       # labels are short; long text is not one
    text = text.replace("*", " ")
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


_ALIAS_LOOKUP = {}
for _key, _names in ALIASES.items():
    for _name in _names:
        _ALIAS_LOOKUP.setdefault(_norm(_name), _key)


# Single words that are fine as a column header but too common inside free text to start a new field.
_TEXT_AMBIGUOUS = {"role", "job", "level", "details", "summary", "place", "closes", "type", "mode", "city"}


def field_for_label(label, strict=False):
    """Map a column header / 'Label:' to a field key, or None. strict=True is used for free text."""
    n = _norm(label)
    if not n or (strict and n in _TEXT_AMBIGUOUS):
        return None
    if n in _ALIAS_LOOKUP:
        return _ALIAS_LOOKUP[n]
    # "salary min aud per year" -> "salary min": longest alias that prefixes the label wins
    best = None
    for alias, key in _ALIAS_LOOKUP.items():
        if len(alias) > 3 and (n.startswith(alias + " ") or n == alias):
            if best is None or len(alias) > len(best[0]):
                best = (alias, key)
    return best[1] if best else None


def _clean_str(val, limit=None):
    if val is None:
        return ""
    if isinstance(val, float) and val.is_integer():
        val = int(val)
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", str(val)).strip()
    return text[:limit] if limit else text


def _money(val):
    """'$120,000', '120k', 120000.0 -> 120000. Returns None when blank/invalid."""
    if val is None or (isinstance(val, str) and not val.strip()):
        return None
    if isinstance(val, (int, float)):
        number = float(val)
    else:
        text = str(val).strip().lower().replace(",", "")
        match = re.search(r"(\d+(?:\.\d+)?)\s*(k)?", text)
        if not match:
            return None
        number = float(match.group(1)) * (1000 if match.group(2) else 1)
    if not 0 <= number <= 10_000_000:           # also refuses NaN
        return None
    return int(round(number))


def _split_items(val):
    if not val:
        return []
    if isinstance(val, (list, tuple)):
        items = [_clean_str(v) for v in val]
    else:
        text = str(val)             # a list written one item per line may contain commas inside an item
        items = re.split(r"[;\n•]+" if re.search(r"[;\n•]", text.strip()) else r",+|\s+-\s+", text)
    return [i for i in (re.sub(r"^[\-\*•\s]+", "", i).strip()[:200] for i in items) if i]


def _pick(value, options, synonyms=None):
    raw = _norm(value)
    if not raw:
        return None
    for opt in options:
        if _norm(opt) == raw or _norm(opt).replace(" ", "") == raw.replace(" ", ""):
            return opt
    for word, opt in (synonyms or {}).items():
        if raw == word or raw.startswith(word):
            return opt
    return None


MODE_SYNONYMS = {"onsite": "On-site", "on site": "On-site", "office": "On-site", "in office": "On-site",
                 "wfh": "Remote", "work from home": "Remote", "fully remote": "Remote", "hybrid": "Hybrid"}
TYPE_SYNONYMS = {"full time": "Full-time", "fulltime": "Full-time", "permanent": "Full-time",
                 "part time": "Part-time", "parttime": "Part-time", "contractor": "Contract", "temp": "Contract",
                 "fixed term": "Contract", "intern": "Internship", "graduate": "Internship"}
EXPERIENCE_SYNONYMS = {"entry": "Entry level", "junior": "Entry level", "graduate": "Entry level",
                       "0 1": "Entry level", "1 3": "1-3 years", "2 4": "1-3 years", "3 5": "3-5 years",
                       "mid": "3-5 years", "senior": "5+ years", "5": "5+ years", "lead": "5+ years",
                       "manager": "Manager", "head": "Manager", "director": "Manager"}


def closing_limits():
    """(first, last) closing date an employer can choose, as Sydney dates: tomorrow, up to the longest paid time on sale.
    With a shorter price, job_store.go_live moves the date back to the last paid day."""
    try:
        days = max((p["days"] or 0 for p in price_plans.plans()), default=0)
    except price_plans.PricesUnavailable:
        days = 0
    today = datetime.now(au_time.ZONE).date()
    return today + timedelta(days=1), today + timedelta(days=days or data.STANDARD_PACKAGE["days"])


def _closing(val):
    """Returns (iso_date_or_None, error_or_None)."""
    if val is None or (isinstance(val, str) and not val.strip()):
        return None, None                   # no date chosen: the job runs its full time from the day it is paid
    if isinstance(val, datetime):
        d = val.date()
    elif isinstance(val, date):
        d = val
    else:
        text = str(val).strip()[:20]
        d = None
        for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d/%m/%y", "%d %b %Y", "%d %B %Y", "%Y/%m/%d"):
            try:
                d = datetime.strptime(text, fmt).date()
                break
            except ValueError:
                continue
        if d is None:
            return None, "Closing Date must look like 2026-12-31 or 31/12/2026."
    first, last = closing_limits()
    if d < first:
        return None, "Closing Date must be after today."
    if d > last:
        return None, (f"Closing Date can be {au_time.label(last.isoformat() + 'T00:00:00Z')} at the latest, because a job "
                      f"is online for {(last - first).days + 1} days.")
    return d.isoformat(), None


def normalize_job(item):
    """Clean one raw job (dict of field key -> value). Returns (job_dict, issues). Never raises."""
    item = item if isinstance(item, dict) else {}
    issues = []
    title = _clean_str(item.get("title"), 120)
    description = _clean_str(item.get("description"), 5000)
    location = _clean_str(item.get("location"), 160)

    industry = _pick(item.get("industry"), data.INDUSTRIES, {"it": "Technology", "tech": "Technology",
                                                             "health": "Healthcare", "trades": "Trades & Services"})
    job_type = _pick(item.get("type"), data.JOB_TYPES, TYPE_SYNONYMS)
    mode = _pick(item.get("mode"), data.WORK_MODES, MODE_SYNONYMS)
    raw_exp = item.get("experience")
    experience = _pick(raw_exp, data.EXPERIENCE_LEVELS, EXPERIENCE_SYNONYMS) if _clean_str(raw_exp) else "3-5 years"
    s_min, s_max = _money(item.get("salary_min")), _money(item.get("salary_max"))
    closing, closing_err = _closing(item.get("closing_date"))

    for key, value in (("title", title), ("description", description), ("location", location)):
        if not value:
            issues.append(f"{LABELS[key]} is required.")
    for key, value, options in (("industry", industry, data.INDUSTRIES), ("type", job_type, data.JOB_TYPES),
                                ("mode", mode, data.WORK_MODES)):
        if not value:
            given = _clean_str(item.get(key), 40)
            issues.append(f"{LABELS[key]} is required." if not given else
                          f"{LABELS[key]} '{given}' is not valid. Use one of: {', '.join(options)}.")
    if experience is None:
        issues.append("Experience Level is not valid. Use one of: " + ", ".join(data.EXPERIENCE_LEVELS) + ".")
    if s_min is None:
        issues.append("Salary Min is required (numbers only).")
    if s_max is None:
        issues.append("Salary Max is required (numbers only).")
    if s_min is not None and s_max is not None and s_max < s_min:
        s_min, s_max = s_max, s_min
    if closing_err:
        issues.append(closing_err)

    responsibilities, requirements = (_split_items(item.get(k))[:10] for k in ("responsibilities", "requirements"))
    for key, value in (("responsibilities", responsibilities), ("requirements", requirements)):
        if not value:
            issues.append(f"{LABELS[key]}: please write at least one.")

    skills = [s[:40] for s in _split_items(item.get("skills"))][:8]
    job = {
        "title": title,
        "description": description,
        "location": location,
        "industry": industry or _clean_str(item.get("industry"), 40),
        "type": job_type or _clean_str(item.get("type"), 40),
        "mode": mode or _clean_str(item.get("mode"), 40),
        "experience": experience or _clean_str(raw_exp, 40),
        "salary_min": s_min if s_min is not None else "",
        "salary_max": s_max if s_max is not None else "",
        "closing_date": closing or _clean_str(item.get("closing_date"), 20) or None,
        "skills": skills or ([industry] if industry else []),
        "responsibilities": responsibilities,
        "requirements": requirements,
        "benefits": _split_items(item.get("benefits"))[:8],
    }
    return job, issues


def _finish(raw_jobs, max_jobs, source):
    """Normalise, de-duplicate and cap a list of raw jobs. Shape kept compatible with the old Excel parser."""
    max_jobs = max_jobs or data.MAX_BULK_JOBS
    jobs, errors, seen = [], [], set()
    for position, (ref, raw) in enumerate(raw_jobs, start=1):
        if not any(_clean_str(v) for v in raw.values()):
            continue
        if len(jobs) >= max_jobs:
            errors.append(f"{ref}: Maximum of {max_jobs} jobs per upload reached. Remaining jobs skipped.")
            break
        job, issues = normalize_job(raw)
        if not job["title"]:
            errors.append(f"{ref}: Missing Job Title. Skipped.")
            continue
        key = job["title"].lower()
        if key in seen:
            errors.append(f"{ref}: Duplicate job title '{job['title']}' within this upload. Skipped.")
            continue
        seen.add(key)
        job["row_number"] = ref
        job["issues"] = issues
        jobs.append(job)
    ready = sum(1 for j in jobs if not j["issues"])
    return {"ok": True, "source": source, "valid_jobs": jobs, "errors": errors, "total_rows": len(raw_jobs),
            "parsed_count": len(jobs), "ready_count": ready,
            "unit_price": _job_price(), "currency": data.JOB_POST_CURRENCY}


def _job_price():
    plan = price_plans.job_plan() or data.STANDARD_PACKAGE
    return plan["price"]


def _fail(message):
    return {"ok": False, "error": message, "valid_jobs": [], "errors": [message], "total_rows": 0}


# ------------------------------------------------------------ table input --
def _rows_to_jobs(rows, ref_label="Row"):
    """rows[0] is the header row. Returns list of (ref, raw_dict) or an error string."""
    rows = [list(r) for r in rows if r is not None]
    # Allow a title/instructions line above the header: use the first row that has a Job Title column.
    header_idx = None
    for idx, row in enumerate(rows[:10]):
        if any(field_for_label(c) == "title" for c in row if c is not None):
            header_idx = idx
            break
    if header_idx is None:
        return "Could not find a 'Job Title' column. Use the field names shown in the upload window."
    mapping = {}
    for col, cell in enumerate(rows[header_idx]):
        key = field_for_label(cell) if cell is not None else None
        if key and key not in mapping.values():
            mapping[col] = key
    out = []
    for offset, row in enumerate(rows[header_idx + 1:], start=header_idx + 2):
        raw = {key: (row[col] if col < len(row) else None) for col, key in mapping.items()}
        out.append((f"{ref_label} {offset}", raw))
    return out


def parse_job_excel(file_stream, max_jobs=None) -> dict:
    try:
        with zipfile.ZipFile(file_stream) as zf:                # zip-bomb guard: a small file can unpack to gigabytes
            if sum(i.file_size for i in zf.infolist()) > MAX_UNPACKED_BYTES:
                return _fail("This Excel file is too large.")
        file_stream.seek(0)
        wb = openpyxl.load_workbook(file_stream, data_only=True, read_only=True)
    except Exception:
        return _fail("This Excel file could not be read. Save it as .xlsx (Excel Workbook) and try again.")
    try:
        ws = wb["Jobs"] if "Jobs" in wb.sheetnames else wb.worksheets[0]
        rows = [r for _, r in zip(range(2000), ws.iter_rows(values_only=True, max_col=MAX_COLUMNS))]
    except Exception:
        return _fail("This Excel file could not be read. Save it as .xlsx (Excel Workbook) and try again.")
    finally:
        wb.close()
    if len(rows) < 2:
        return _fail("The file is empty or has no job rows under the header.")
    result = _rows_to_jobs(rows)
    if isinstance(result, str):
        return _fail(result)
    return _finish(result, max_jobs, "excel")


def parse_job_csv(raw_bytes, max_jobs=None) -> dict:
    text = _decode(raw_bytes)
    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    try:
        rows = [r[:MAX_COLUMNS] for _, r in zip(range(2000), csv.reader(io.StringIO(text), dialect))]
    except csv.Error:
        return _fail("This CSV file could not be read. Save it again as CSV and try once more.")
    if len(rows) < 2:
        return _fail("The CSV file is empty or has no job rows under the header.")
    result = _rows_to_jobs(rows)
    if isinstance(result, str):
        return _fail(result)
    return _finish(result, max_jobs, "csv")


# ------------------------------------------------------- "Label: value" text --
_LINE_LABEL = re.compile(r"^\s*(?:\d+[.)]\s*)?([A-Za-z][A-Za-z /&()*-]{1,40}?)\s*[:：=\-–]\s*(.*)$")
_SEPARATOR = re.compile(r"^\s*(?:-{3,}|={3,}|_{3,}|\*{3,}|job\s*#?\s*\d+\s*:?)\s*$", re.I)


def parse_key_value_text(text, max_jobs=None, source="text") -> dict:
    jobs, current, last_key = [], {}, None

    def flush():
        if any(_clean_str(v) for v in current.values()):
            jobs.append((f"Job {len(jobs) + 1}", dict(current)))

    for line in (text or "").splitlines()[:20000]:
        if _SEPARATOR.match(line):
            flush()
            current, last_key = {}, None
            continue
        match = _LINE_LABEL.match(line)
        key = field_for_label(match.group(1), strict=True) if match else None
        if key:
            if key == "title" and current.get("title"):
                flush()                                   # a new "Job Title:" starts the next job
                current = {}
            current[key] = match.group(2).strip()[:MAX_FIELD_CHARS]
            last_key = key
        elif line.strip() and last_key and len(current.get(last_key, "")) < MAX_FIELD_CHARS:
            joiner = "\n" if last_key in ("responsibilities", "requirements", "benefits", "skills") else " "
            current[last_key] = (current.get(last_key, "") + joiner + line.strip()[:MAX_FIELD_CHARS]).strip()
    flush()
    if not jobs:
        return _fail("No jobs found. Write each job as 'Field name: value' lines, starting with 'Job Title:'.")
    return _finish(jobs, max_jobs, source)


def _decode(raw_bytes):
    for enc in ("utf-8-sig", "utf-16", "cp1252", "latin-1"):
        try:
            text = raw_bytes.decode(enc)
            if enc == "utf-16" and "\x00" in text:
                continue
            return text
        except UnicodeDecodeError:
            continue
    return raw_bytes.decode("utf-8", errors="replace")


# ------------------------------------------------------------------ Word --
_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _docx_text(node):
    parts = []
    for el in node.iter():
        if el.tag == _W + "t" and el.text:
            parts.append(el.text)
        elif el.tag in (_W + "tab",):
            parts.append(" ")
        elif el.tag in (_W + "br", _W + "cr"):
            parts.append("\n")
    return "".join(parts)


def parse_job_docx(raw_bytes, max_jobs=None) -> dict:
    try:
        with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
            info = zf.getinfo("word/document.xml")
            if info.file_size > 20 * 1024 * 1024:            # zip-bomb guard
                return _fail("This Word document is too large.")
            xml = zf.read(info)
        if b"<!DOCTYPE" in xml[:2048] or b"<!ENTITY" in xml:     # Word never writes these (entity-expansion attack)
            return _fail("This file is not a real Word document.")
        root = ET.fromstring(xml)                            # nosec B314 - external entities are not resolved
    except Exception:
        return _fail("This Word file could not be read. Save it as .docx and try again.")
    body = root.find(_W + "body")
    if body is None:
        return _fail("This Word document is empty.")
    # 1) A table whose header row has a Job Title column -> one job per row.
    for tbl in body.iter(_W + "tbl"):
        rows = [[_docx_text(tc).strip() for tc in tr.findall(_W + "tc")] for tr in tbl.findall(_W + "tr")]
        result = _rows_to_jobs(rows) if len(rows) >= 2 else "no table"
        if not isinstance(result, str):
            return _finish(result, max_jobs, "word")
    # 2) Otherwise "Field name: value" paragraphs.
    lines = [_docx_text(p) for p in body.iter(_W + "p")]
    return parse_key_value_text("\n".join(lines), max_jobs, "word")


# ------------------------------------------------------------------- PDF --
def parse_job_pdf(raw_bytes, max_jobs=None) -> dict:
    try:
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(raw_bytes))
        if reader.is_encrypted:
            return _fail("This PDF is password protected. Remove the password and upload it again.")
        pages = [(page.extract_text() or "") for page in reader.pages[:60]]
    except Exception:
        return _fail("This PDF could not be read. Export it again from Word or upload the Excel template.")
    text = "\n".join(pages)
    if not text.strip():
        return _fail("No text was found in this PDF (scanned image?). Upload a text PDF, Word or Excel file.")
    return parse_key_value_text(text, max_jobs, "pdf")


# -------------------------------------------------------------- dispatcher --
def parse_upload(filename, raw_bytes, max_jobs=None) -> dict:
    """Pick the parser from the file extension AND check the file content really is that type."""
    name = (filename or "").lower().strip()
    ext = next((e for e in ALLOWED_EXTENSIONS if name.endswith(e)), None)
    if not ext:
        if name.endswith((".xls", ".doc")):
            return _fail("Old .xls/.doc files are not supported. Save as .xlsx or .docx and upload again.")
        return _fail("Upload an Excel (.xlsx), CSV, Word (.docx), PDF or text (.txt) file.")
    if not raw_bytes:
        return _fail("The file is empty.")
    if len(raw_bytes) > MAX_FILE_BYTES:
        return _fail("The file is larger than 5 MB.")
    is_zip = raw_bytes[:4] == b"PK\x03\x04"
    if ext in (".xlsx", ".docx") and not is_zip:
        return _fail("This file is not a real Excel/Word document.")
    if ext == ".pdf" and not raw_bytes[:1024].lstrip().startswith(b"%PDF"):
        return _fail("This file is not a real PDF.")
    if ext == ".xlsx":
        return parse_job_excel(io.BytesIO(raw_bytes), max_jobs)
    if ext == ".docx":
        return parse_job_docx(raw_bytes, max_jobs)
    if ext == ".pdf":
        return parse_job_pdf(raw_bytes, max_jobs)
    if ext == ".csv":
        return parse_job_csv(raw_bytes, max_jobs)
    text = _decode(raw_bytes)
    # A .txt laid out as a table (tab/comma separated with a header row) also works.
    first = text.lstrip().splitlines()[0] if text.strip() else ""
    if ("\t" in first or first.count(",") >= 2) and field_for_label(re.split(r"[\t,]", first)[0]) == "title":
        return parse_job_csv(raw_bytes, max_jobs)
    return parse_key_value_text(text, max_jobs, "text")


# --------------------------------------------------------------- templates --
SAMPLE_JOBS = [
    {"title": "Senior Python Engineer", "description": "Build and scale our cloud recruitment platform.",
     "location": "Sydney, NSW, Australia", "industry": "Technology", "type": "Full-time", "mode": "Hybrid",
     "salary_min": 120000, "salary_max": 150000, "experience": "5+ years",
     "closing_date": (date.today() + timedelta(days=30)).isoformat(), "skills": "Python, Flask, PostgreSQL, Docker",
     "responsibilities": "Design backend services, Lead technical design, Review code",
     "requirements": "5+ years Python, PostgreSQL, REST APIs", "benefits": "Flexible hours, Learning budget"},
    {"title": "Product Designer (UI/UX)", "description": "Design simple, friendly journeys for job seekers.",
     "location": "Melbourne, VIC, Australia", "industry": "Design", "type": "Full-time", "mode": "Remote",
     "salary_min": 85000, "salary_max": 105000, "experience": "1-3 years",
     "closing_date": (date.today() + timedelta(days=30)).isoformat(), "skills": "Figma, UI/UX, Prototyping",
     "responsibilities": "User research, Figma prototypes, Work with engineers",
     "requirements": "Figma, Design systems, Portfolio", "benefits": "Work from anywhere in Australia"},
]


def _header(field):
    return field[0] + (" *" if field[2] else "")


def generate_job_template() -> io.BytesIO:
    """Excel template: 'Jobs' sheet (headers + 2 samples) and an 'Instructions' sheet listing every field."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Jobs"
    header_fill = PatternFill(start_color="0A1236", end_color="0A1236", fill_type="solid")
    req_fill = PatternFill(start_color="5D4FE0", end_color="5D4FE0", fill_type="solid")
    header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    sample_font = Font(name="Calibri", size=10, color="333333")
    sample_fill = PatternFill(start_color="F8FAFC", end_color="F8FAFC", fill_type="solid")
    thin = Side(style="thin", color="E2E8F0")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    ws.append([_header(f) for f in BULK_FIELDS])
    for col, field in enumerate(BULK_FIELDS, start=1):
        cell = ws.cell(row=1, column=col)
        cell.fill = req_fill if field[2] else header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        ws.column_dimensions[get_column_letter(col)].width = max(len(field[0]) + 6, 20)
    for sample in SAMPLE_JOBS:
        ws.append([sample.get(f[1], "") for f in BULK_FIELDS])
        for col in range(1, len(BULK_FIELDS) + 1):
            c = ws.cell(row=ws.max_row, column=col)
            c.font, c.fill, c.border = sample_font, sample_fill, border
    ws.row_dimensions[1].height = 30
    ws.freeze_panes = "A2"

    info = wb.create_sheet("Instructions")
    info.append(["Field", "Required?", "What to enter"])
    for cell in info[1]:
        cell.font, cell.fill = header_font, header_fill
    for field in BULK_FIELDS:
        info.append([field[0], "Required" if field[2] else "Optional", field[4]])
    info.append([])
    info.append([f"One job per row on the 'Jobs' sheet. Up to {data.MAX_BULK_JOBS} jobs per upload."])
    info.append([f"Each job costs A${price_plans.money(_job_price())} AUD. "
                 f"Example: 10 jobs = A${price_plans.money(_job_price() * 10)} AUD."])
    info.append(["Delete the two sample rows before uploading."])
    info.column_dimensions["A"].width = 22
    info.column_dimensions["B"].width = 12
    info.column_dimensions["C"].width = 90

    output = io.BytesIO()
    wb.save(output)
    output.seek(0)
    return output


def generate_csv_template() -> io.BytesIO:
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow([_header(f) for f in BULK_FIELDS])
    for sample in SAMPLE_JOBS:
        writer.writerow([sample.get(f[1], "") for f in BULK_FIELDS])
    return io.BytesIO(("﻿" + out.getvalue()).encode("utf-8"))


def key_value_template_lines():
    lines = [
        "JOBFLEX bulk job upload",
        f"Write one block per job. Start each job with 'Job Title:'. Separate jobs with a line of dashes (---).",
        "Fields marked * are required.",
        "",
    ]
    for i, sample in enumerate(SAMPLE_JOBS):
        if i:
            lines += ["---", ""]
        for field in BULK_FIELDS:
            lines.append(f"{field[0]}{' *' if field[2] else ''}: {sample.get(field[1], '')}")
        lines.append("")
    return lines


def generate_text_template() -> io.BytesIO:
    return io.BytesIO(("\n".join(key_value_template_lines()) + "\n").encode("utf-8"))


def generate_docx_template() -> io.BytesIO:
    """A minimal valid .docx (no extra libraries) with 'Field: value' blocks. Can be saved as PDF from Word."""
    from xml.sax.saxutils import escape

    def para(text, bold=False):
        run_props = "<w:rPr><w:b/></w:rPr>" if bold else ""
        return f'<w:p><w:r>{run_props}<w:t xml:space="preserve">{escape(text)}</w:t></w:r></w:p>'

    body = []
    for line in key_value_template_lines():
        body.append(para(line, bold=line.startswith("JOBFLEX") or line.startswith("Job Title")))
    document = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>'
                + "".join(body) + "<w:sectPr/></w:body></w:document>")
    content_types = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                     '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                     '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                     '<Default Extension="xml" ContentType="application/xml"/>'
                     '<Override PartName="/word/document.xml" ContentType="application/'
                     'vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>')
    rels = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/'
            'officeDocument" Target="word/document.xml"/></Relationships>')
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", rels)
        zf.writestr("word/document.xml", document)
    buf.seek(0)
    return buf


TEMPLATES = {
    "xlsx": (generate_job_template, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
             "JOBFLEX_Job_Upload_Template.xlsx"),
    "csv": (generate_csv_template, "text/csv", "JOBFLEX_Job_Upload_Template.csv"),
    "docx": (generate_docx_template, "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
             "JOBFLEX_Job_Upload_Template.docx"),
    "txt": (generate_text_template, "text/plain", "JOBFLEX_Job_Upload_Template.txt"),
}
