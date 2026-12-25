"""Salary guide: what the job ads on JOBFLEX in Australia offer. Real ads only; no figure is estimated or bought in.

A figure is shown only when at least MIN_ADS ads stand behind it. Until then the page says that there are not enough ads.
"""
from statistics import median

import data
import job_store

MIN_ADS = 5
MAX_AGE_DAYS = 365
YEARLY = (10_000, 1_000_000)        # outside this range the amount is an hourly rate, a typing mistake or a test
STATES = {"nsw", "vic", "qld", "wa", "sa", "act", "tas", "nt"}
GROUPS = {"industry": ("Industry", data.INDUSTRIES), "experience": ("Experience", data.EXPERIENCE_LEVELS),
          "type": ("Job type", data.JOB_TYPES)}


def _counts(job):
    """An ad that has been online in the last year, in Australia (amounts are in local currency), with a yearly salary."""
    country = job["location"].rsplit(",", 1)[-1].strip().lower()
    return (job["status"] in ("Approved", job_store.EXPIRED) and job["posted_days_ago"] <= MAX_AGE_DAYS
            and (country == "australia" or country in STATES)
            and YEARLY[0] <= job["salary_min"] <= job["salary_max"] <= YEARLY[1])


def _figures(ads):
    if len(ads) < MIN_ADS:
        return {"ads": len(ads), "enough": False}
    return {"ads": len(ads), "enough": True, "middle": round(median((a["salary_min"] + a["salary_max"]) / 2 for a in ads), -2),
            "low": round(median(a["salary_min"] for a in ads), -2), "high": round(median(a["salary_max"] for a in ads), -2)}


def build(words="", **chosen):
    """{"all": figures, "groups": {key: (label, [(name, figures)])}} for the ads that match the search."""
    wanted = words.lower().split()
    ads = [j for j in job_store.all_jobs() if _counts(j) and all(w in j["title"].lower() for w in wanted)
           and all(not value or j[key] == value for key, value in chosen.items())]
    groups = {}
    for key, (label, options) in GROUPS.items():
        if not chosen.get(key):
            rows = [(name, _figures([a for a in ads if a[key] == name])) for name in options]
            groups[key] = (label, [r for r in rows if r[1]["ads"]])
    return {"all": _figures(ads), "groups": groups}
