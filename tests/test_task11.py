"""Resume Studio and Interview Practice, without an AI key: honest answers, nothing invented."""
import unittest
from unittest import mock

import app
import groq_service
import seeker_store as store

RESUME = "Backend developer with experience in Python, FastAPI, Docker, and PostgreSQL databases. Built REST APIs."


class ResumeAndInterviewTests(unittest.TestCase):
    def setUp(self):
        app.app.config["TESTING"] = True
        self.client = app.app.test_client()
        with self.client.session_transaction() as sess:
            sess["seeker_id"] = 1

    # ------------------------------------------------------------ resume --
    def test_resume_check_says_where_the_score_comes_from(self):
        res = self.client.post("/api/seeker/resume/analyze", data={"target_role": "Backend Engineer", "resume_text": RESUME})
        self.assertEqual(res.status_code, 200)
        report = res.get_json()["report"]
        self.assertEqual(report["source"], "basic")
        self.assertTrue(0 <= report["ats_score"] <= 100)
        self.assertTrue(report["points_to_increase_weightage"])

    # --------------------------------------------------------- interview --
    def make_plan(self, days=5):
        res = self.client.post("/api/seeker/interview/generate", json={"job_role": "Nurse", "target_days": days})
        self.assertEqual(res.status_code, 200)
        return res.get_json()["plan"]

    def test_empty_page_and_plan_page(self):
        page = self.client.get("/seeker/interview-practice", follow_redirects=True).get_data(as_text=True)
        self.assertIn("Target Interview Setup", page)
        self.assertNotIn("Lesson of the day", page)
        self.make_plan()
        page = self.client.get("/seeker/interview-practice", follow_redirects=True).get_data(as_text=True)
        self.assertIn("Lesson of the day", page)
        self.assertIn("general interview lessons", page)            # built-in lessons are not passed off as AI

    def test_plan_has_the_asked_days_and_leaves_the_profile_alone(self):
        before = store.get_profile(1).get("headline")
        plan = self.make_plan(6)
        self.assertEqual([d["day"] for d in plan["days"]], [1, 2, 3, 4, 5, 6])
        for day in plan["days"]:
            self.assertTrue(day["handwritten_note"] and day["mock_questions"] and day["diagnostic_quiz"])
        self.assertEqual(store.get_profile(1).get("headline"), before)

    def test_answers_are_saved_and_retrain_puts_weak_topics_first(self):
        plan = self.make_plan()
        self.assertFalse(self.client.post("/api/seeker/interview/retrain", json={}).get_json()["ok"])
        quiz = plan["days"][2]["diagnostic_quiz"][0]
        wrong = next(i for i in range(len(quiz["options"])) if i != quiz["correct_index"])
        r = self.client.post("/api/seeker/interview/answer", json={"day": 3, "question": 0, "choice": wrong}).get_json()
        self.assertEqual((r["ok"], r["correct"]), (True, False))
        self.assertIn('"answers"', self.client.get("/seeker/interview-practice", follow_redirects=True).get_data(as_text=True))
        again = self.client.post("/api/seeker/interview/retrain", json={}).get_json()["plan"]
        self.assertEqual(again["days"][0]["title"], plan["days"][2]["title"])
        self.assertEqual(again["days"][0]["answers"], {})

    def test_bad_answers_are_refused(self):
        self.make_plan()
        for bad in ({}, {"day": 99, "question": 0, "choice": 0}, {"day": 1, "question": 0, "choice": 77},
                    {"day": "x", "question": None, "choice": []}):
            self.assertGreaterEqual(self.client.post("/api/seeker/interview/answer", json=bad).status_code, 400, bad)

    def test_ask_never_invents_an_answer(self):
        body = {"topic": "Teamwork", "question": "How do I talk about a conflict?"}
        self.assertEqual(self.client.post("/api/seeker/interview/ask", json=body).status_code, 503)
        with mock.patch.object(groq_service, "call_groq", return_value=("Tell a short story.", None)):
            self.assertEqual(self.client.post("/api/seeker/interview/ask", json=body).get_json()["answer"], "Tell a short story.")

    def test_job_matches_page(self):
        self.assertIn("Your job matches", self.client.get("/seeker/matches").get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()
