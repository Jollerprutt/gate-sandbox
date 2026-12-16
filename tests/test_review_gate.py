"""The review gate's scripts (.github/review-gate/review_gate.py): who may start a review, what of the
reviewer's answer is posted, and how the gate finds its own earlier rounds. No network."""
import importlib.util
import json
import os
import unittest

_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".github", "review-gate",
                     "review_gate.py")
_spec = importlib.util.spec_from_file_location("review_gate", _PATH)
rg = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rg)

CFG = rg.load_config()
SLUG = "caroline-test"
HEAD = "a" * 40
OLD = "b" * 40


class FakeGitHub:
    def __init__(self, **answers):
        self.answers = answers

    def get(self, path):
        return self.answers[path]

    def get_all(self, path, key=None):
        return self.answers.get(path, [])


def pull(author="mallory", association="NONE", **more):
    pr = {"number": 7, "state": "open", "draft": False, "labels": [], "author_association": association,
          "user": {"login": author, "id": 99, "type": "User"}, "changed_files": 2, "additions": 10, "deletions": 1,
          "head": {"sha": HEAD}, "base": {"ref": "main"}, "title": "A change"}
    pr.update(more)
    return pr


def comment_event(body, login, association, pr_number=7):
    return {"issue": {"number": pr_number, "pull_request": {}},
            "comment": {"body": body, "user": {"login": login}, "author_association": association}}


def gate_review(rnd, head, review_id=1, when="2026-12-15T10:00:00Z", ts="none"):
    return {"id": review_id, "submitted_at": when, "user": {"login": SLUG + "[bot]", "type": "Bot"},
            "body": "text\n\n<!-- caroline-gate round=%d head=%s slack_ts=%s -->" % (rnd, head, ts)}


def answer(**more):
    review = {"stage": 1, "verdict": None, "closing": "", "summary_sentence": "It breaks.",
              "comments": [{"path": "a.py", "line": 3, "severity": "must", "body": "breaks on a second run",
                            "suggestion": None}],
              "outside_diff": [], "earlier_points": [], "guessed_conventions": [], "could_not_check": [],
              "run_notes": [], "working_map": [], "reply": ""}
    review.update(more)
    return review


class Decide(unittest.TestCase):
    def decide(self, name, event, gh=None):
        return rg.decide(name, event, CFG, gh or FakeGitHub(), SLUG, today="2026-12-15")

    def test_a_collaborators_pull_request_starts_a_review(self):
        out = self.decide("pull_request_target", {"pull_request": pull("owner", "OWNER")})
        self.assertEqual((out["decision"], out["pr"], out["kind"]), ("run", "7", "event"))

    def test_an_outsiders_pull_request_is_held(self):
        out = self.decide("pull_request_target", {"pull_request": pull()})
        self.assertEqual(out["decision"], "hold")

    def test_draft_closed_skip_label_and_bots_are_skipped(self):
        for pr in (pull("owner", "OWNER", draft=True), pull("owner", "OWNER", state="closed"),
                   pull("owner", "OWNER", labels=[{"name": "Skip-Review"}]),
                   pull("owner", "OWNER", user={"login": "dependabot[bot]", "id": 1, "type": "Bot"})):
            self.assertEqual(self.decide("pull_request_target", {"pull_request": pr})["decision"], "skip")

    def test_only_a_review_request_on_a_pull_request_counts(self):
        gh = FakeGitHub(**{"pulls/7": pull()})
        for body in ("looks good", "please /review", "/reviewer", ""):
            self.assertEqual(self.decide("issue_comment", comment_event(body, "owner", "OWNER"), gh)["decision"],
                             "skip")
        event = comment_event("/review", "owner", "OWNER")
        del event["issue"]["pull_request"]
        self.assertEqual(self.decide("issue_comment", event, gh)["decision"], "skip")

    def test_a_maintainers_request_runs_and_may_ask_for_a_full_review(self):
        gh = FakeGitHub(**{"pulls/7": pull()})
        out = self.decide("issue_comment", comment_event("/review from scratch", "owner", "OWNER"), gh)
        self.assertEqual((out["decision"], out["kind"], out["from_scratch"]), ("run", "request", True))

    def test_speaking_to_the_reviewer_by_name_is_a_request(self):
        names = ["caroline", "caroline-test"]
        yes = ["@caroline please look again", "Thanks! @Caroline-Test can you check the lock now?",
               "Caroline, why is the test a must?", "hi caroline: one more round please",
               "Caroline can you do a full review", "caroline?"]
        no = ["I think Caroline was wrong about this", "caroline-remembers posted twice", "see caroline.py",
              "mail me at x@caroline.example", "Carolines comment is fixed", "", "/reviewcaroline"]
        for body in yes:
            self.assertTrue(rg.is_addressed(body, names), body)
        for body in no:
            self.assertFalse(rg.is_addressed(body, names), body)
        gh = FakeGitHub(**{"pulls/7": pull()})
        out = self.decide("issue_comment", comment_event("Caroline, a complete review please", "owner", "OWNER"), gh)
        self.assertEqual((out["decision"], out["from_scratch"]), ("run", True))
        event = comment_event("@caroline look", "caroline-test[bot]", "NONE")
        event["comment"]["user"]["type"] = "Bot"
        self.assertEqual(self.decide("issue_comment", event, gh)["decision"], "skip")

    def test_a_strangers_request_is_ignored(self):
        gh = FakeGitHub(**{"pulls/7": pull()})
        self.assertEqual(self.decide("issue_comment", comment_event("/review", "eve", "NONE"), gh)["decision"],
                         "skip")

    def test_the_author_needs_a_maintainers_request_first(self):
        event = comment_event("/review from scratch", "mallory", "NONE")
        gh = FakeGitHub(**{"pulls/7": pull()})
        out = self.decide("issue_comment", event, gh)
        self.assertEqual((out["decision"], out["from_scratch"]), ("hold", False))
        opened = [{"body": "/review", "author_association": "OWNER"}]
        gh = FakeGitHub(**{"pulls/7": pull(), "issues/7/comments": opened,
                           "pulls/7/files": [{"filename": "a.py"}]})
        self.assertEqual(self.decide("issue_comment", event, gh)["decision"], "run")
        self.assertEqual(self.decide("pull_request_target", {"pull_request": pull()}, gh)["decision"], "run")
        # the author's own /review does not open it
        own = [{"body": "/review", "author_association": "NONE"}]
        gh = FakeGitHub(**{"pulls/7": pull(), "issues/7/comments": own})
        self.assertEqual(self.decide("issue_comment", event, gh)["decision"], "hold")

    def test_an_opened_pull_request_is_still_held_when_large_or_touching_workflows_or_asked_too_often(self):
        opened = [{"body": "/review", "author_association": "COLLABORATOR"}]
        event = comment_event("/review", "mallory", "NONE")
        cases = [
            FakeGitHub(**{"pulls/7": pull(changed_files=51), "issues/7/comments": opened}),
            FakeGitHub(**{"pulls/7": pull(additions=2000, deletions=1), "issues/7/comments": opened}),
            FakeGitHub(**{"pulls/7": pull(), "issues/7/comments": opened,
                          "pulls/7/files": [{"filename": ".github/workflows/tests.yml"}]}),
            FakeGitHub(**{"pulls/7": pull(), "issues/7/comments": opened, "pulls/7/files": [],
                          "pulls/7/reviews": [gate_review(i, HEAD, i, "2026-12-15T0%d:00:00Z" % i)
                                              for i in range(1, 6)]}),
        ]
        for gh in cases:
            self.assertEqual(self.decide("issue_comment", event, gh)["decision"], "hold")


class Rounds(unittest.TestCase):
    def test_only_the_apps_own_marked_reviews_count(self):
        forged = {"id": 5, "user": {"login": "mallory", "type": "User"}, "submitted_at": "2026-12-15T11:00:00Z",
                  "body": "<!-- caroline-gate round=9 head=%s slack_ts=none -->" % HEAD}
        other_bot = dict(forged, id=6, user={"login": "other[bot]", "type": "Bot"})
        found = rg.gate_reviews([forged, other_bot, gate_review(2, HEAD, 2), gate_review(1, OLD, 1)], SLUG)
        self.assertEqual([(t[0], t[1]) for t in found], [(1, OLD), (2, HEAD)])

    def fetch(self, **lists):
        answers = {"pulls/7": pull(), "pulls/7/commits": [{"sha": HEAD}], "pulls/7/files": [],
                   "issues/7/comments": [], "pulls/7/reviews": [], "pulls/7/comments": [],
                   "commits/%s/check-runs" % HEAD: []}
        answers.update(lists)
        return rg.fetch(FakeGitHub(**answers), 7, CFG, SLUG)[1]

    def test_first_review(self):
        context = self.fetch()
        self.assertEqual((context["round"], context["previous"], context["nothing_changed"]), (1, None, False))

    def test_a_later_round_knows_the_previous_review(self):
        context = self.fetch(**{"pulls/7/reviews": [gate_review(1, OLD, 11, ts="1797.5")],
                               "pulls/7/comments": [{"id": 3, "pull_request_review_id": 11,
                                                     "created_at": "2026-12-15T10:00:00Z"}]})
        self.assertEqual(context["round"], 2)
        self.assertEqual((context["previous"]["head"], context["previous"]["slack_ts"],
                          context["previous"]["comment_ids"]), (OLD, "1797.5", [3]))
        self.assertFalse(context["nothing_changed"])

    def test_nothing_changed_means_same_head_and_nothing_written_but_the_request(self):
        reviews = [gate_review(1, HEAD, 11)]
        request = {"body": "/review", "created_at": "2026-12-15T12:00:00Z"}
        self.assertTrue(self.fetch(**{"pulls/7/reviews": reviews, "issues/7/comments": [request]})["nothing_changed"])
        asked = {"body": "Caroline, why is line 3 a must?", "created_at": "2026-12-15T12:00:00Z"}
        self.assertFalse(self.fetch(**{"pulls/7/reviews": reviews, "issues/7/comments": [asked]})["nothing_changed"])
        reply = {"body": "done in the last commit", "created_at": "2026-12-15T12:00:00Z"}
        self.assertFalse(self.fetch(**{"pulls/7/reviews": reviews, "issues/7/comments": [reply]})["nothing_changed"])
        inline = {"id": 9, "pull_request_review_id": 12, "created_at": "2026-12-15T12:00:00Z"}
        self.assertFalse(self.fetch(**{"pulls/7/reviews": reviews, "pulls/7/comments": [inline]})["nothing_changed"])


class Validate(unittest.TestCase):
    lines = {"a.py": {1, 2, 3}}

    def test_right_side_lines(self):
        patch = "@@ -1,3 +1,4 @@\n a\n-b\n+c\n+d\n e\n\\ No newline at end of file\n@@ -10,0 +20,1 @@\n+z"
        self.assertEqual(rg.right_side_lines(patch), {1, 2, 3, 4, 20})
        self.assertEqual(rg.right_side_lines(None), set())

    def test_a_good_answer_passes(self):
        out = rg.validate(answer(), self.lines)
        self.assertEqual((len(out["comments"]), out["outside_diff"], out["verdict"]), (1, [], None))

    def test_a_comment_off_the_diff_moves_to_the_body(self):
        for comment in ({"path": "a.py", "line": 9}, {"path": "b.py", "line": 3}):
            full = dict(answer()["comments"][0], **comment)
            out = rg.validate(answer(comments=[full]), self.lines)
            self.assertEqual((out["comments"], len(out["outside_diff"])), ([], 1))

    def test_what_cannot_be_posted_is_refused(self):
        bad = [
            answer(stage=3),
            answer(stage=2),
            answer(stage=2, verdict="MERGE"),
            answer(comments=[]),
            answer(comments=[dict(answer()["comments"][0], severity="blocker")]),
            answer(comments=[dict(answer()["comments"][0], path="a`b")]),
            answer(comments=[dict(answer()["comments"][0], line="3")]),
            answer(comments=[dict(answer()["comments"][0], body="token ghp_" + "a" * 36)]),
            answer(closing="-----BEGIN OPENSSH PRIVATE KEY-----"),
            answer(run_notes=["sk-ant-oat01-abc"]),
            answer(comments=[answer()["comments"][0]] * 41),
            answer(comments="none"),
            "not an object",
        ]
        for review in bad:
            with self.assertRaises(rg.Invalid):
                rg.validate(review, self.lines)

    def test_stage_one_may_rest_on_an_earlier_point_that_is_still_open(self):
        point = {"status": "open", "path": "a.py", "line": 3, "what": "second run breaks"}
        rg.validate(answer(comments=[], earlier_points=[point]), self.lines)
        with self.assertRaises(rg.Invalid):
            rg.validate(answer(comments=[], earlier_points=[dict(point, status="resolved")]), self.lines)

    def test_text_cannot_mention_hide_a_comment_or_run_on(self):
        out = rg.validate(answer(closing="ask @owner <!-- caroline-gate round=9 -->", summary_sentence="x" * 999),
                          self.lines)
        self.assertNotIn("@owner", out["closing"])
        self.assertNotIn("<!--", out["closing"])
        self.assertEqual(len(out["summary_sentence"]), 300)

    def test_a_suggestion_is_posted_unchanged_or_dropped(self):
        def suggestion(text):
            comment = dict(answer()["comments"][0], suggestion=text)
            return rg.validate(answer(comments=[comment]), self.lines)["comments"][0]["suggestion"]
        self.assertEqual(suggestion("    @property\n"), "    @property")
        self.assertIsNone(suggestion("x\n```\n@everyone"))
        self.assertIsNone(suggestion(""))


class Compose(unittest.TestCase):
    context = {"pr": 7, "head": HEAD, "round": 2, "author": "mallory", "author_is_maintainer": False,
               "repo": "o/r", "author_id": 99}

    def test_stage_one_body(self):
        point = {"status": "resolved", "path": "a.py", "line": 3, "what": "second run breaks"}
        outside = [{"path": "b.py", "line": 8, "severity": "should", "body": "use the helper"}]
        review = rg.validate(answer(earlier_points=[point], outside_diff=outside, closing="Which port?"),
                             {"a.py": {3}})
        body = rg.compose_body(review, self.context, CFG, "1797.5")
        self.assertIn("@mallory, this PR is waiting on you: 1 must, 1 should.", body)
        self.assertIn("**Round 2: earlier points**\n- resolved: `a.py:3` second run breaks", body)
        self.assertIn("- `b.py:8` should: use the helper", body)
        self.assertIn("**How to respond**", body)
        self.assertTrue(body.endswith("<!-- caroline-gate round=2 head=%s slack_ts=1797.5 -->" % HEAD))
        self.assertEqual(len(rg.MARKER_RE.findall(body)), 1)

    def test_a_reply_names_who_asked(self):
        review = rg.validate(answer(reply="Because the gate's principles ask for a test."), {"a.py": {3}})
        body = rg.compose_body(review, dict(self.context, requested_by="mallory"), CFG, None)
        self.assertTrue(body.startswith("**In reply to `mallory`:** Because"))
        self.assertNotIn("In reply to", rg.compose_body(review, self.context, CFG, None))

    def test_stage_two_body_and_outcome(self):
        review = rg.validate(answer(stage=2, verdict="READY", comments=[], closing="**Verdict:** READY. Fine."),
                             {})
        body = rg.compose_body(review, self.context, CFG, None)
        self.assertNotIn("How to respond", body)
        self.assertNotIn("@mallory", body)
        self.assertIn("slack_ts=none", body)
        self.assertEqual(rg.outcome(review, self.context)[1], "Ready for maintainer")
        self.assertEqual(rg.outcome(review, dict(self.context, author_is_maintainer=True))[1], "Ready to merge")

    def test_inline_comments(self):
        comment = dict(answer()["comments"][0], suggestion="x = 1")
        review = rg.validate(answer(comments=[comment]), {"a.py": {3}})
        self.assertEqual(rg.compose_comments(review), [{
            "path": "a.py", "line": 3, "side": "RIGHT",
            "body": "must: breaks on a second run\n\n```suggestion\nx = 1\n```"}])


class Small(unittest.TestCase):
    def test_extract(self):
        self.assertEqual(rg.extract({"structured_output": {"stage": 1}}), {"stage": 1})
        self.assertEqual(rg.extract({"result": 'Here:\n```json\n{"stage": 2}\n```'}), {"stage": 2})
        self.assertEqual(rg.extract([{"type": "system"}, {"type": "result", "structured_output": {"a": 1}}]),
                         {"a": 1})
        with self.assertRaises(ValueError):
            rg.extract({"result": "no"})

    def test_ci_pending_leaves_out_the_gates_own_jobs(self):
        runs = [{"name": "unit", "status": "in_progress", "details_url": "https://github.com/o/r/actions/runs/5/job/1"},
                {"name": "app", "status": "completed", "details_url": "https://github.com/o/r/actions/runs/5/job/2"},
                {"name": "review", "status": "in_progress", "details_url": "https://github.com/o/r/actions/runs/9/job/3"},
                {"name": "external", "status": "queued", "details_url": None}]
        self.assertEqual(rg.ci_pending(runs, "9"), ["external", "unit"])
        self.assertEqual(rg.ci_pending(runs, None), ["external", "review", "unit"])

    def test_slack(self):
        self.assertEqual(rg.slack_escape("a <!channel> & b"), "a &lt;!channel&gt; &amp; b")
        self.assertEqual(rg.slack_escape("**Verdict:** READY, `a*b`"), "*Verdict:* READY, `a*b`")
        self.assertEqual(rg.parse_slack_map('"99=U01AB, Owner=W2C;\nbad=x 5="'), {"99": "U01AB", "owner": "W2C"})
        parts = rg.split_message("T", "\n\n".join(["x" * 900] * 5))
        self.assertEqual(len(parts), 3)
        self.assertTrue(parts[0].startswith("*T (1 of 3)*"))

    def test_the_schema_and_the_checks_agree(self):
        with open(os.path.join(os.path.dirname(_PATH), "schema.json"), encoding="utf-8") as f:
            schema = json.load(f)
        self.assertEqual(set(schema["required"]), set(answer()))
        self.assertEqual(set(schema["properties"]["verdict"]["enum"]) - {None}, set(rg.VERDICTS))


if __name__ == "__main__":
    unittest.main()
