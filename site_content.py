"""Website texts the admin can change: home page, contact and footer, announcement bar, privacy policy and terms.

* Texts are stored as DATA in public.app_settings (key "content:<group>"), only the ones that were changed.
* They are plain text. Templates escape them, so HTML, scripts or template code typed here is shown, never run.
* {job_price}, {job_days}, {support_email}, {company} and {acn} are filled in (simple replacement, not templates).
"""
import logging
import re
from datetime import datetime, timezone

import au_time
import legal_texts
import price_plans
import settings_store
import validators as v
from db import get_db

log = logging.getLogger(__name__)

LINE, TEXT, CHECK, DATE = "line", "text", "check", "date"
MAX_SECTIONS, MAX_SECTION_TEXT = 25, 8000


class ContentError(ValueError):
    def __init__(self, message, field=None):
        super().__init__(message)
        self.field = field


def _f(key, label, default, limit=160, kind=LINE, optional=False):
    return {"key": key, "label": label, "default": default, "limit": limit, "kind": kind, "optional": optional}


_SLIDES = [
    ("Find work that moves you forward.", "Better opportunities. Faster connections. JOBFLEX matches job seekers with "
     "employers who are ready to hire — in any country."),
    ("Discover roles built around your skills.", "See a plain-language match indicator before you apply — no guessing "
     "whether you are a fit."),
    ("Hiring made human, not automated.", "Employers move real candidates through a visible pipeline, from application "
     "to offer."),
    ("Opportunities from every country, one platform.", "From Sydney to Singapore, London to New York — full-time, "
     "part-time, casual, contract, remote and hybrid roles."),
]
# (icon, colour, title, text)
_CARDS = [
    ("git-branch", "icon-badge-indigo", "Clearer connections", "See how your skills line up with a role before you apply, "
     "with plain match indicators — not a black box."),
    ("zap", "icon-badge-mint", "Faster hiring", "Employers move candidates through a visible pipeline, so nobody applies "
     "into the void."),
    ("shield-check", "icon-badge-amber", "Trusted listings", "Our team can remove any job that breaks our rules, keeping "
     "the marketplace genuine on both sides."),
    ("brain-circuit", "icon-badge-indigo", "AI-powered matching", "Smart recommendations surface roles that fit your "
     "skills, experience and goals."),
    ("file-text", "icon-badge-mint", "Smart profile builder", "Build a standout profile in minutes and let employers see "
     "what you bring."),
    ("bell-ring", "icon-badge-rose", "Instant job alerts", "Get notified the moment a role matching your preferences goes "
     "live."),
    ("line-chart", "icon-badge-amber", "Application tracking", "Follow every application from submitted to offer with a "
     "clear visual pipeline."),
]
_STEPS = [
    ("Create your profile", "Add your skills and experience so employers understand what you bring."),
    ("Find your match", "Search and filter thousands of roles worldwide, or let recommendations find you."),
    ("Apply and track", "Submit your application and follow its progress through every stage."),
]


def _pairs(prefix, name, rows, optional_from=1):
    out = []
    for i, (title, text) in enumerate(rows, 1):
        free = i >= optional_from
        out += [_f(f"{prefix}_{i}_title", f"{name} {i}: title", title, 90, optional=free),
                _f(f"{prefix}_{i}_text", f"{name} {i}: text", text, 300, TEXT, optional=True)]
    return out


GROUPS = {
    "home": {"name": "Home page", "icon": "home", "page": "index",
             "hint": "Empty the title of a picture text (2 to 4) or a card to hide it.", "fields": [
                 _f("badge", "Small label above the title", "Built for the global job market", 60),
                 *_pairs("slide", "Big title", _SLIDES, 2),
                 _f("why_title", "Reasons: title", "Why job seekers and employers choose JOBFLEX", 90),
                 _f("why_text", "Reasons: text", "A marketplace built around real connections, not endless scrolling.",
                    300, TEXT, True),
                 *_pairs("card", "Card", [(t, x) for _, _, t, x in _CARDS]),
                 _f("steps_title", "Steps: title", "Getting started takes three steps", 90),
                 *_pairs("step", "Step", _STEPS, 99),
                 _f("cta_title", "Employers: title", "Hiring? Get in front of job seekers worldwide.", 90),
                 _f("cta_text", "Employers: text", "Post a job in minutes and reach thousands of active job seekers "
                    "around the world.", 300, TEXT, True)]},
    "contact": {"name": "Contact and footer", "icon": "mail", "page": "contact",
                "hint": "The email address, company name and ACN are used everywhere on the website.", "fields": [
                    _f("support_email", "Support email address", "support@jobflex.com.au", 120),
                    _f("company", "Company name", "JOBFLEX PTY LTD", 80),
                    _f("acn", "ACN (9 digits)", "704 224 877", 11),
                    _f("contact_text", "Contact page: text under the title", "Questions about your account, a job post, a "
                       "payment or your privacy? Email us.", 300, TEXT, True),
                    _f("contact_title", "Contact page: box title", "Email support", 60),
                    _f("contact_help", "Contact page: box text", "Please include the email address on your account and, "
                       "for a job post, its title. Never send us your password or card details.", 600, TEXT, True),
                    _f("footer_title", "Footer: first line", "Your next career awaits.", 80, optional=True),
                    _f("footer_text", "Footer: text", "Find work that moves you forward. A worldwide employment "
                       "marketplace connecting job seekers and employers.", 300, TEXT, True)]},
    "announcement": {"name": "Announcement bar", "icon": "megaphone", "page": "index",
                     "hint": "One line at the top of every page, for example a holiday notice.", "fields": [
                         _f("on", "Show the announcement", False, kind=CHECK),
                         _f("text", "Text", "", 200, optional=True),
                         _f("until", "Last day to show it (empty = until you switch it off)", "", kind=DATE, optional=True)]},
    "privacy": {"name": "Privacy Policy", "icon": "lock", "page": "privacy", "sections": legal_texts.PRIVACY_SECTIONS,
                "hint": "These are legal texts. Ask a lawyer before you change the meaning.",
                "fields": [_f("subtitle", "Line under the title (put the new date here)", legal_texts.PRIVACY_SUBTITLE, 200)]},
    "terms": {"name": "Terms of Service", "icon": "scroll-text", "page": "terms", "sections": legal_texts.TERMS_SECTIONS,
              "hint": "These are legal texts. Ask a lawyer before you change the meaning. {job_price} and {job_days} "
                      "always show today's price.",
              "fields": [_f("subtitle", "Line under the title (put the new date here)", legal_texts.TERMS_SUBTITLE, 200)]},
}


# ------------------------------------------------------------- reading --
def _stored(group):
    value = settings_store.get(f"content:{group}")
    return value if isinstance(value, dict) else {}


def values(group):
    """The texts as the admin typed them (or the original ones)."""
    spec, saved = GROUPS[group], _stored(group)
    out = {f["key"]: saved.get(f["key"], f["default"]) for f in spec["fields"]}
    if "sections" in spec:
        out["sections"] = [dict(s) for s in saved["sections"]] if saved.get("sections") else \
            [{"title": t, "body": b} for t, b in spec["sections"]]
    return out


def changed(group):
    return bool(_stored(group))


def _fill(text):
    own, plan = values("contact"), price_plans.job_plan()
    words = {"support_email": own["support_email"], "company": own["company"], "acn": own["acn"],
             "job_price": price_plans.money(plan["price"]) if plan else "", "job_days": price_plans.period(plan["days"]) if plan else ""}
    for word, value in words.items():
        text = text.replace("{" + word + "}", str(value))
    return text


_MARKS = re.compile(r"\*\*(?P<bold>[^*]+)\*\*|\*(?P<italic>[^*]+)\*|(?P<email>\{support_email\})")


def _segments(text):
    """'a **b** c' -> [("", "a "), ("bold", "b"), ("", " c")]; the template escapes each piece."""
    out, at = [], 0
    for m in _MARKS.finditer(text):
        if m.start() > at:
            out.append(("", _fill(text[at:m.start()])))
        kind = m.lastgroup
        out.append((kind, _fill(m.group(kind))))
        at = m.end()
    if text[at:]:
        out.append(("", _fill(text[at:])))
    return out


def blocks(text):
    """Plain text -> [{"kind": "p" | "ul", "lines": [segments, ...]}]"""
    out = []
    for line in (text or "").split("\n"):
        line = line.strip()
        kind = "ul" if line.startswith("- ") else "p"
        if not line:
            out.append(None)
        elif out and out[-1] and out[-1]["kind"] == kind:
            out[-1]["lines"].append(_segments(line[2:] if kind == "ul" else line))
        else:
            out.append({"kind": kind, "lines": [_segments(line[2:] if kind == "ul" else line)]})
    return [b for b in out if b]


def page(group):
    """The texts ready for a template."""
    out = {k: _fill(t) if isinstance(t, str) else t for k, t in values(group).items() if k != "sections"}
    if group == "home":
        def pairs(prefix, count):
            return [{"title": out[f"{prefix}_{i}_title"], "text": out[f"{prefix}_{i}_text"], "n": i}
                    for i in range(1, count + 1) if out[f"{prefix}_{i}_title"]]
        out["slides"] = pairs("slide", len(_SLIDES))
        out["steps"] = pairs("step", len(_STEPS))
        out["cards"] = [{**c, "icon": _CARDS[c["n"] - 1][0], "colour": _CARDS[c["n"] - 1][1]} for c in pairs("card", len(_CARDS))]
    if "sections" in GROUPS[group]:
        out["sections"] = [{"title": _fill(s["title"]), "blocks": blocks(s["body"])} for s in values(group)["sections"]]
    return out


def announcement():
    """The text of the bar, or '' when it is off or over."""
    now = values("announcement")
    if not now["on"] or (now["until"] and now["until"] < au_time.day(datetime.now(timezone.utc))):
        return ""
    return _fill(now["text"])


# -------------------------------------------------------------- saving --
def _clean(field, raw):
    if field["kind"] == CHECK:
        return raw in (True, "1", "on", "true")
    text = str(raw or "").replace("\r\n", "\n").strip()
    if field["kind"] == LINE:
        text = v.clean_text(text, field["limit"] + 1)
    if field["kind"] == DATE:
        if text and not au_time.parse(text):
            raise ContentError("Choose a real date.", field["key"])
        return text[:10]
    if len(text) > field["limit"]:
        raise ContentError(f"{field['label']}: use at most {field['limit']} characters.", field["key"])
    if not text and not field["optional"]:
        raise ContentError(f"{field['label']} is needed.", field["key"])
    return text


def _sections(form):
    titles, bodies = form.get("section_title"), form.get("section_body")
    if not isinstance(titles, list) or not isinstance(bodies, list) or len(titles) != len(bodies):
        raise ContentError("The sections could not be read. Reload the page and try again.")
    out = []
    for i, (title, body) in enumerate(zip(titles, bodies), 1):
        title, body = v.clean_text(str(title or ""), 161), str(body or "").replace("\r\n", "\n").strip()
        if not title and not body:
            continue
        if not title or not body:
            raise ContentError(f"Section {i} needs a title and a text.")
        if len(title) > 160 or len(body) > MAX_SECTION_TEXT:
            raise ContentError(f"Section {i} is too long (title 160, text {MAX_SECTION_TEXT} characters).")
        out.append({"title": title, "body": body})
    if not 1 <= len(out) <= MAX_SECTIONS:
        raise ContentError(f"Use between 1 and {MAX_SECTIONS} sections.")
    return out


def save(group, form):
    """Check and store one group. Raises ContentError (bad input) or a database error (nothing was saved)."""
    spec = GROUPS[group]
    new = {f["key"]: _clean(f, form.get(f["key"])) for f in spec["fields"]}
    if group == "contact":
        problem = v.validate_email(new["support_email"])
        if problem:
            raise ContentError(problem, "support_email")
        digits = v.digits_only(new["acn"])
        if len(digits) != 9:
            raise ContentError("The ACN has 9 digits.", "acn")
        new["acn"] = f"{digits[:3]} {digits[3:6]} {digits[6:]}"
    if group == "announcement" and new["on"] and not new["text"]:
        raise ContentError("Type the text to show.", "text")
    kept = {f["key"]: new[f["key"]] for f in spec["fields"] if new[f["key"]] != f["default"]}
    if "sections" in spec:
        sections = _sections(form)
        if [(s["title"], s["body"]) for s in sections] != [tuple(s) for s in spec["sections"]]:
            kept["sections"] = sections
    _store(group, kept)


def reset(group):
    """Back to the original texts."""
    _store(group, {})


def _store(group, value):
    key = f"content:{group}"
    get_db().table("app_settings").upsert({"key": key, "value": value,
                                           "updated_at": datetime.now(timezone.utc).isoformat()}, on_conflict="key").execute()
    settings_store.forget(key)
