"""CV files: checking, reading and private storage (Supabase Storage bucket, migration_007).

* The type is decided from the file's CONTENT. The name and the browser's MIME type are never trusted.
* Files are stored under a random name; the original name is kept encrypted in seeker_cvs.
* The bucket is private. After the caller has checked who is asking, link() gives an address that works for
  LINK_SECONDS and always downloads (a CV is never displayed inside this site).
* There is no virus scanner: macro-enabled Word files are refused, but a PDF is stored as it is.
"""
import io
import logging
import re
import secrets
import zipfile
from datetime import datetime, timezone
from xml.etree import ElementTree as ET

import encryption
from db import get_db

log = logging.getLogger(__name__)

BUCKET = "candidate-cvs"
TABLE = "seeker_cvs"
MAX_BYTES = 5 * 1024 * 1024
MAX_XML_BYTES = 20 * 1024 * 1024
MAX_PAGES = 60
LINK_SECONDS = 60
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
MIME = {"pdf": "application/pdf", "docx": DOCX, "txt": "text/plain"}


WRONG_TYPE = "Upload a PDF, Word (.docx) or text (.txt) file."


class CVError(Exception):
    """Message is safe to show to the visitor."""


class CVUnreadable(CVError):
    """The type is right but no text could be read from it."""


class CVUnavailable(CVError):
    """Storage is not set up or not reachable."""


# ------------------------------------------------------------------ check --
def kind_of(raw, filename):
    """'pdf' | 'docx' | 'txt' from the content; raises CVError for anything else, or if the name says otherwise."""
    kind = _sniff(raw)
    ext = (filename or "").lower().rsplit(".", 1)[-1]
    if ext == "pdf" and kind != "pdf":
        raise CVError("Invalid PDF file signature. This file is not a real PDF.")
    if ext == "docx" and kind != "docx":
        raise CVError("This file is not a real Word document.")
    if ext not in ("pdf", "docx", "txt", "md") or (kind != "txt" and ext != kind):
        raise CVError(WRONG_TYPE)
    return kind


def _sniff(raw):
    if not raw:
        raise CVError("The file is empty.")
    if len(raw) > MAX_BYTES:
        raise CVError("The file is larger than 5 MB.")
    if raw.startswith(b"%PDF-"):
        return "pdf"
    if raw.startswith(b"PK\x03\x04"):
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as zf:
                names = set(zf.namelist())
        except zipfile.BadZipFile:
            names = set()
        if "word/document.xml" not in names:
            return "unknown"
        if any(n.lower().endswith("vbaproject.bin") for n in names):
            raise CVError("Word files with macros are not accepted. Save it as a normal .docx or PDF.")
        return "docx"
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = "\x00"
    if any(ord(c) < 32 and c not in "\t\r\n\f" for c in text):
        return "unknown"
    return "txt"


def extract_text(raw, filename):
    """(kind, text) of an uploaded CV. Raises CVError when it cannot be read."""
    kind = kind_of(raw, filename)
    try:
        if kind == "pdf":
            text = _pdf_text(raw)
        elif kind == "docx":
            text = _docx_text(raw)
        else:
            text = raw.decode("utf-8-sig")
    except CVError:
        raise
    except Exception as exc:           # damaged or deliberately broken file; never show parser details
        log.info("CV could not be read (%s, %s)", kind, type(exc).__name__)
        raise CVUnreadable("This file could not be read. Export it again as PDF and try once more.") from None
    return kind, text.replace("\x00", "").strip()


def _pdf_text(raw):
    import pypdf
    reader = pypdf.PdfReader(io.BytesIO(raw))
    if reader.is_encrypted:
        raise CVUnreadable("This PDF is password protected. Remove the password and upload it again.")
    return "\n".join(page.extract_text() or "" for page in reader.pages[:MAX_PAGES])


def _docx_text(raw):
    from excel_service import _W, _docx_text as node_text
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        info = zf.getinfo("word/document.xml")
        if info.file_size > MAX_XML_BYTES:                       # zip-bomb guard
            raise CVError("This Word document is too large.")
        xml = zf.read(info)
    if b"<!DOCTYPE" in xml[:2048] or b"<!ENTITY" in xml:         # Word never writes these (entity-expansion attack)
        raise CVError("This file is not a real Word document.")
    return "\n".join(node_text(p) for p in ET.fromstring(xml).iter(_W + "p"))  # nosec B314 - checked above


def _clean_name(filename, kind):
    """A safe download name with the extension of the real type."""
    stem = re.sub(r"[^\w .()-]+", "_", (filename or "").replace("\\", "/").rsplit("/", 1)[-1])
    stem = re.sub(r"\.[A-Za-z0-9]{1,5}$", "", stem).strip(" ._") or "CV"
    return f"{stem[:80]}.{kind}"


# ---------------------------------------------------------------- storage --
def _bucket():
    return get_db().storage.from_(BUCKET)


def _table_missing(exc):
    return getattr(exc, "code", "") in ("PGRST205", "42P01")


def get(seeker_id):
    """{storage_path, file_name, size_bytes, uploaded_at, ...} of the saved CV, or None."""
    try:
        rows = get_db().table(TABLE).select("*").eq("seeker_id", seeker_id).limit(1).execute().data or []
    except Exception as exc:
        if _table_missing(exc):
            return None
        raise CVUnavailable("CV files are not available right now. Please try again.") from exc
    return encryption.decrypt_row(TABLE, rows[0]) if rows else None


def owners(seeker_ids):
    """The seekers in this list who have a saved CV."""
    found, ids = set(), list(seeker_ids)
    try:
        for start in range(0, len(ids), 200):
            rows = get_db().table(TABLE).select("seeker_id").in_("seeker_id", ids[start:start + 200]).execute().data
            found |= {r["seeker_id"] for r in rows or []}
    except Exception as exc:
        log.warning("CV lookup failed (%s)", type(exc).__name__)
    return found


def save(seeker_id, filename, raw):
    """Check and store a CV; replaces the previous one. Returns its details."""
    kind, _text = extract_text(raw, filename)
    previous = get(seeker_id)
    path = f"seekers/{int(seeker_id)}/{secrets.token_hex(16)}.{kind}"
    row = {"seeker_id": seeker_id, "storage_path": path, "file_name": _clean_name(filename, kind),
           "content_type": MIME[kind], "size_bytes": len(raw), "uploaded_at": datetime.now(timezone.utc).isoformat()}
    try:
        _bucket().upload(path, raw, {"content-type": MIME[kind], "upsert": "false"})
    except Exception as exc:
        log.error("CV upload failed (%s)", type(exc).__name__)
        raise CVUnavailable("Saving CV files is not available yet. Please try again later.") from None
    try:
        get_db().table(TABLE).upsert(encryption.encrypt_row(TABLE, row), on_conflict="seeker_id").execute()
    except Exception as exc:
        log.error("CV record could not be saved (%s)", type(exc).__name__)
        _remove_file(path)                         # never leave a file nobody can find or delete
        raise CVUnavailable("Saving CV files is not available yet. Please try again later.") from None
    if previous:
        _remove_file(previous["storage_path"])
    return row


def link(seeker_id):
    """Temporary download address. THE CALLER must already have checked that this person may see the CV."""
    cv = get(seeker_id)
    if not cv:
        return None
    try:
        signed = _bucket().create_signed_url(cv["storage_path"], LINK_SECONDS, {"download": cv["file_name"] or "CV"})
    except Exception as exc:
        log.error("CV link could not be created (%s)", type(exc).__name__)
        raise CVUnavailable("This CV cannot be opened right now. Please try again.") from None
    return signed["signedURL"]


def delete(seeker_id):
    """Delete the file and its record. Raises CVUnavailable if the file may still exist."""
    cv = get(seeker_id)
    if not cv:
        return False
    if not _remove_file(cv["storage_path"]):
        raise CVUnavailable("The CV file could not be deleted right now. Please try again.")
    get_db().table(TABLE).delete().eq("seeker_id", seeker_id).execute()
    return True


def _remove_file(path):
    try:
        _bucket().remove([path])
        return True
    except Exception as exc:
        log.error("CV file could not be deleted (%s)", type(exc).__name__)
        return False
