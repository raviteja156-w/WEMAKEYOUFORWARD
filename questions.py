"""Screening questions: an employer asks up to MAX_QUESTIONS on a job ad, an applicant answers them when applying.

The answer an employer hopes for ("want") is shown to the employer only. Nobody is rejected automatically.
The answers are stored with the wording of the question at that time, so a later change of the ad does not alter them.
"""
import json

import validators as v

MAX_QUESTIONS, MAX_TEXT, MAX_ANSWER = 8, 200, 500
KINDS = {"yesno": "Yes or no", "text": "Short answer"}
YES_NO = ("Yes", "No")


class QuestionError(ValueError):
    """The input is not valid. The message is shown to the person."""


def clean(raw):
    """The questions of a job form (a list, or the same list as JSON text) -> database value. Empty rows are left out."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw or "[]")
        except ValueError:
            raw = None
    if not isinstance(raw, list) or not all(isinstance(item, dict) for item in raw):
        raise QuestionError("The questions could not be read. Please add them again.")
    out = []
    for item in raw:
        text = v.clean_text(str(item.get("text") or ""), MAX_TEXT + 1)
        if not text:
            continue
        if len(text) > MAX_TEXT:
            raise QuestionError(f"Use at most {MAX_TEXT} characters for a question.")
        kind = item.get("kind") if item.get("kind") in KINDS else "text"
        want = item.get("want") if kind == "yesno" and item.get("want") in YES_NO else ""
        out.append({"text": text, "kind": kind, "want": want})
    if len(out) > MAX_QUESTIONS:
        raise QuestionError(f"Ask at most {MAX_QUESTIONS} questions.")
    return out


def answered(questions, answers):
    """[{"q", "a", "want"}] to store with the application. Every question needs an answer."""
    answers = answers if isinstance(answers, list) else []
    out = []
    for number, q in enumerate(questions):
        raw = answers[number] if number < len(answers) else ""
        text = v.clean_text(raw, MAX_ANSWER) if isinstance(raw, str) else ""
        if not text or (q["kind"] == "yesno" and text not in YES_NO):
            raise QuestionError(f"Please answer question {number + 1}.")
        out.append({"q": q["text"], "a": text, "want": q["want"]})
    return out


def wanted(answers):
    """(answers that are what the employer hoped for, how many were asked), or None when the employer named none."""
    asked = [x for x in answers if x.get("want")]
    return (sum(1 for x in asked if x["a"] == x["want"]), len(asked)) if asked else None
