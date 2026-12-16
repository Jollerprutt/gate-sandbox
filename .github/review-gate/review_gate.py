#!/usr/bin/env python3
"""The review gate's own scripts, run by .github/workflows/review-gate.yml. Standard library only.

  decide   which pull request the event is about and whether a review may start (run, hold or skip)
  fetch    writes what GitHub knows about the pull request to .pr-data/ for the reviewer to read
  extract  takes the reviewer's answer out of Claude Code's output file
  post     checks the reviewer's answer and posts it: one review, the labels, the Slack report

The reviewer (a model) reads the pull request and holds no credential that can write. `post` holds them and
is the only thing that writes, and it writes only what passes its checks. Everything the model returns is
data: it is never executed and never used as an address, a label name or a login.
"""
import datetime
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
MARKER_RE = re.compile(r"<!-- caroline-gate round=(\d+) head=([0-9a-f]{40}) slack_ts=(\S+) -->")
TRUSTED = ("OWNER", "MEMBER", "COLLABORATOR")
VERDICTS = ("READY", "DECIDE", "REWORK", "SPLIT", "BLOCKED")
SEVERITIES = ("must", "question", "should")
SECRET_RE = re.compile(
    r"sk-ant-|gh[opsur]_[A-Za-z0-9]{20}|github_pat_|xox[abeprs]-|-----BEGIN [A-Z ]*PRIVATE KEY|AKIA[0-9A-Z]{16}")
MAX_COMMENTS = 40
MAX_LIST = 60

HOW_TO_RESPOND = """**How to respond**
1. Answer each question as a reply under the comment it belongs to, and push your changes. Do all of it before the next step.
2. Then ask for another round: comment `/review` on this pull request, write to the reviewer by name in a comment, or set the pull request to draft and back to "Ready for review".
3. A round takes up to half an hour. Answers and commits made while a round runs are not seen until the next one."""


def load_config():
    with open(os.path.join(HERE, "config.json"), encoding="utf-8") as f:
        return json.load(f)


# ---------------------------------------------------------------------------------------------- GitHub


class GitHub:
    def __init__(self, repo, token):
        self.repo = repo
        self.token = token

    def call(self, method, path, body=None):
        """(status, parsed body, headers). Never raises on an HTTP status."""
        url = path if path.startswith("https://") else "https://api.github.com/repos/%s/%s" % (self.repo, path)
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Accept", "application/vnd.github+json")
        req.add_header("X-GitHub-Api-Version", "2022-11-28")
        if self.token:
            req.add_header("Authorization", "Bearer " + self.token)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                raw, status, headers = resp.read(), resp.status, resp.headers
        except urllib.error.HTTPError as e:
            raw, status, headers = e.read(), e.code, e.headers
        try:
            parsed = json.loads(raw) if raw else None
        except ValueError:
            parsed = None
        return status, parsed, headers

    def get(self, path):
        status, parsed, _ = self.call("GET", path)
        if status != 200:
            raise RuntimeError("GitHub GET %s: %s %s" % (path, status, (parsed or {}).get("message", "")))
        return parsed

    def get_all(self, path, key=None):
        """Every page of a list. `key` names the list inside an object answer (check runs)."""
        out = []
        url = path + ("&" if "?" in path else "?") + "per_page=100"
        while url:
            status, parsed, headers = self.call("GET", url)
            if status != 200:
                raise RuntimeError("GitHub GET %s: %s" % (url, status))
            out.extend(parsed[key] if key else parsed)
            m = re.search(r'<([^>]+)>;\s*rel="next"', headers.get("Link", "") or "")
            url = m.group(1) if m else None
        return out


def is_gate_review(review, app_slug):
    """A review this gate posted: by the app's own bot account, carrying the marker."""
    user = review.get("user") or {}
    if user.get("type") != "Bot":
        return False
    if app_slug and user.get("login", "").lower() != (app_slug + "[bot]").lower():
        return False
    return bool(MARKER_RE.search(review.get("body") or ""))


def gate_reviews(reviews, app_slug):
    """[(round, head, slack_ts, review)] oldest first."""
    out = []
    for r in reviews:
        if is_gate_review(r, app_slug):
            m = MARKER_RE.search(r["body"])
            out.append((int(m.group(1)), m.group(2), m.group(3), r))
    out.sort(key=lambda t: (t[0], t[3].get("submitted_at") or ""))
    return out


def is_command(body):
    """A comment whose first line is the /review command."""
    first = (body or "").strip().splitlines()[0].strip() if (body or "").strip() else ""
    return first == "/review" or first.startswith("/review ")


def is_addressed(body, names):
    """A comment that speaks to the reviewer by name: "@name ...", or a first line that opens with the name,
    as in "Name, please look again" or "Hi Name: ...". A name inside a sentence is not enough."""
    body = (body or "").strip()
    if not body or not names:
        return False
    alt = "|".join(re.escape(n) for n in names)
    if re.search(r"(?<![\w/@.-])@(?:%s)(?![\w])" % alt, body, re.I):
        return True
    first = body.splitlines()[0].strip()
    greeting = r"(?:(?:hi|hey|hello|ok|okay|thanks|thank you|please)[,!]?\s+)?"
    return bool(re.match(r"^%s(?:%s)(?:\s*[,:!?]|\s+(?:please|can|could|would|will|do|did|is|are|why|what|how)\b)"
                         % (greeting, alt), first, re.I))


def reviewer_names(cfg, app_slug):
    return list(cfg.get("names", [])) + ([app_slug] if app_slug else [])


def is_review_request(body, names=()):
    return is_command(body) or is_addressed(body, names)


def wants_full_review(body):
    text = (body or "").lower()
    return any(p in text for p in ("from scratch", "full review", "complete review", "whole review"))


# ---------------------------------------------------------------------------------------------- decide


def decide(event_name, event, cfg, gh, app_slug, today=None):
    """{decision: run|hold|skip, pr, reason, kind, from_scratch}.

    run   a review starts
    hold  nothing is reviewed until a maintainer comments /review; the pull request gets the held label
    skip  nothing happens at all
    kind  event (the pull request was opened or marked ready) or request (somebody commented /review)
    """
    out = {"decision": "skip", "pr": "", "reason": "", "kind": "event", "from_scratch": False, "comment_id": ""}
    names = reviewer_names(cfg, app_slug)

    def result(decision, reason):
        out["decision"], out["reason"] = decision, reason
        return out

    if event_name == "pull_request_target":
        pr = event["pull_request"]
        requester = pr["user"]["login"]
        requester_trusted = pr.get("author_association") in TRUSTED
    elif event_name == "issue_comment":
        if event["issue"].get("pull_request") is None or not is_review_request(event["comment"].get("body"), names):
            return result("skip", "not a request to the reviewer on a pull request")
        if (event["comment"].get("user") or {}).get("type") == "Bot":
            return result("skip", "the comment is a bot's")
        out["kind"] = "request"
        out["comment_id"] = str(event["comment"].get("id", ""))
        requester = event["comment"]["user"]["login"]
        requester_trusted = event["comment"].get("author_association") in TRUSTED
        pr = gh.get("pulls/%d" % event["issue"]["number"])
        if requester_trusted:
            out["from_scratch"] = wants_full_review(event["comment"]["body"])
    else:
        return result("skip", "event %s is not handled" % event_name)

    number = pr["number"]
    out["pr"] = str(number)
    author = pr["user"]["login"]
    if pr.get("state") != "open":
        return result("skip", "the pull request is closed")
    if pr.get("draft"):
        return result("skip", "the pull request is a draft")
    labels = [l["name"].lower() for l in pr.get("labels", [])]
    if cfg["skip_label"].lower() in labels:
        return result("skip", "label %s" % cfg["skip_label"])
    if (pr.get("user") or {}).get("type") == "Bot":
        return result("skip", "the author is a bot")
    if requester_trusted:
        return result("run", "asked for by %s" % requester)
    if requester != author:
        return result("skip", "%s is neither the author nor a maintainer" % requester)

    # The author, without write access. A maintainer's /review on this pull request opens it for them.
    comments = gh.get_all("issues/%d/comments" % number)
    opened = any(c.get("author_association") in TRUSTED and is_review_request(c.get("body"), names)
                 for c in comments)
    if not opened:
        return result("hold", "the author is not a collaborator; a maintainer's /review starts the first review")
    if pr.get("changed_files", 0) > cfg["max_changed_files"]:
        return result("hold", "%d files changed, more than %d" % (pr["changed_files"], cfg["max_changed_files"]))
    lines = pr.get("additions", 0) + pr.get("deletions", 0)
    if lines > cfg["max_changed_lines"]:
        return result("hold", "%d lines changed, more than %d" % (lines, cfg["max_changed_lines"]))
    files = gh.get_all("pulls/%d/files" % number)
    if any(f["filename"].startswith(".github/") for f in files):
        return result("hold", "the pull request changes files under .github/")
    today = today or datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    rounds_today = [t for t in gate_reviews(gh.get_all("pulls/%d/reviews" % number), app_slug)
                    if (t[3].get("submitted_at") or "").startswith(today)]
    if len(rounds_today) >= cfg["max_rounds_per_day"]:
        return result("hold", "%d rounds today already" % len(rounds_today))
    return result("run", "asked for by the author")


# ---------------------------------------------------------------------------------------------- fetch


def right_side_lines(patch):
    """The line numbers of the new file that a review comment may be attached to."""
    lines, n = set(), None
    for line in (patch or "").splitlines():
        m = re.match(r"@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@", line)
        if m:
            n = int(m.group(1))
        elif n is None or line.startswith("-") or line.startswith("\\"):
            continue
        else:
            lines.add(n)
            n += 1
    return lines


def is_bare_command(body):
    """/review with nothing else to read: it asks for a round and adds nothing to the pull request."""
    text = (body or "").strip().lower()
    return text in ("/review", "/review from scratch", "/review full review")


def fetch(gh, number, cfg, app_slug):
    """(raw, context). raw: name -> what the GitHub API returned. context: what the gate worked out."""
    pr = gh.get("pulls/%d" % number)
    head = pr["head"]["sha"]
    raw = {
        "pr": pr,
        "commits": gh.get_all("pulls/%d/commits" % number),
        "files": gh.get_all("pulls/%d/files" % number),
        "issue_comments": gh.get_all("issues/%d/comments" % number),
        "reviews": gh.get_all("pulls/%d/reviews" % number),
        "review_comments": gh.get_all("pulls/%d/comments" % number),
        "check_runs": gh.get_all("commits/%s/check-runs" % head, key="check_runs"),
    }
    earlier = gate_reviews(raw["reviews"], app_slug)
    context = {
        "pr": number,
        "head": head,
        "base_ref": pr["base"]["ref"],
        "author": pr["user"]["login"],
        "maintainer": cfg["maintainer"],
        "author_is_maintainer": pr["user"]["login"].lower() == cfg["maintainer"].lower(),
        "round": earlier[-1][0] + 1 if earlier else 1,
        "previous": None,
        "nothing_changed": False,
    }
    if earlier:
        rnd, prev_head, slack_ts, review = earlier[-1]
        gate_ids = {t[3]["id"] for t in earlier}
        context["previous"] = {
            "round": rnd,
            "head": prev_head,
            "slack_ts": None if slack_ts == "none" else slack_ts,
            "review_id": review["id"],
            "submitted_at": review.get("submitted_at"),
            "body": review.get("body"),
            "comment_ids": [c["id"] for c in raw["review_comments"] if c.get("pull_request_review_id") == review["id"]],
        }
        since = review.get("submitted_at") or ""
        newer = [c for c in raw["issue_comments"] if (c.get("created_at") or "") > since
                 and not is_bare_command(c.get("body"))]
        newer += [c for c in raw["review_comments"] if (c.get("created_at") or "") > since
                  and c.get("pull_request_review_id") not in gate_ids]
        newer += [r for r in raw["reviews"] if (r.get("submitted_at") or "") > since and r["id"] not in gate_ids]
        context["nothing_changed"] = prev_head == head and not newer
    return raw, context


def ci_pending(check_runs, own_run_id):
    """The names of the head commit's checks that have not finished, leaving out this workflow run's own jobs."""
    own = "/actions/runs/%s/" % own_run_id if own_run_id else None
    return sorted(c["name"] for c in check_runs
                  if c.get("status") != "completed" and not (own and own in (c.get("details_url") or "")))


def cmd_fetch():
    cfg = load_config()
    gh = GitHub(os.environ["GITHUB_REPOSITORY"], os.environ.get("GH_TOKEN"))
    number = int(os.environ["PR_NUMBER"])
    # The reviewer reads the state of CI, so give the other checks time to finish first.
    deadline = time.time() + 60 * cfg["wait_for_ci_minutes"]
    while True:
        head = gh.get("pulls/%d" % number)["head"]["sha"]
        pending = ci_pending(gh.get_all("commits/%s/check-runs" % head, key="check_runs"),
                             os.environ.get("GITHUB_RUN_ID"))
        if not pending or time.time() > deadline:
            break
        print("waiting for CI: %s" % ", ".join(pending))
        time.sleep(30)
    raw, context = fetch(gh, number, cfg, os.environ.get("APP_SLUG", ""))
    context["ci_still_running"] = pending
    # This run's own jobs are not the pull request's CI; the reviewer should not see itself as unfinished.
    own = "/actions/runs/%s/" % os.environ.get("GITHUB_RUN_ID", "-")
    raw["check_runs"] = [c for c in raw["check_runs"] if own not in (c.get("details_url") or "")]
    context["run_kind"] = os.environ.get("RUN_KIND", "event")
    context["request"] = None
    if os.environ.get("COMMENT_ID"):
        comment = gh.get("issues/comments/%s" % os.environ["COMMENT_ID"])
        if not is_bare_command(comment.get("body")):
            context["request"] = {"by": comment["user"]["login"],
                                  "by_maintainer": comment.get("author_association") in TRUSTED,
                                  "text": (comment.get("body") or "")[:3000]}
    context["from_scratch"] = os.environ.get("FROM_SCRATCH") == "true"
    out_dir = os.environ.get("PR_DATA_DIR", ".pr-data")
    os.makedirs(out_dir, exist_ok=True)
    for name, value in list(raw.items()) + [("context", context)]:
        with open(os.path.join(out_dir, name + ".json"), "w", encoding="utf-8") as f:
            json.dump(value, f, indent=1)
    skip = context["nothing_changed"] and not context["from_scratch"]
    set_outputs({"nothing_changed": "true" if skip else "false", "head": context["head"],
                 "base_ref": context["base_ref"]})


# ---------------------------------------------------------------------------------------------- extract


def extract(claude_output):
    """The review object from `claude -p --output-format json`: the structured output, or JSON in the text."""
    if isinstance(claude_output, list):  # a list of messages: the result message is the last one
        claude_output = [m for m in claude_output if isinstance(m, dict) and m.get("type") == "result"][-1]
    structured = claude_output.get("structured_output")
    if isinstance(structured, dict):
        return structured
    text = claude_output.get("result") or ""
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < start:
        raise ValueError("the reviewer returned no JSON object")
    return json.loads(text[start:end + 1])


def cmd_extract():
    with open(sys.argv[2], encoding="utf-8") as f:
        review = extract(json.load(f))
    with open(sys.argv[3], "w", encoding="utf-8") as f:
        json.dump({"pr": int(os.environ["PR_NUMBER"]), "head": os.environ["PR_HEAD"], "review": review}, f)


# ---------------------------------------------------------------------------------------------- checks


class Invalid(Exception):
    pass


def clean_text(value, limit, what):
    """Text from the model, made safe to post: no credential, no mention, no hidden comment, bounded."""
    if not isinstance(value, str):
        raise Invalid("%s is not text" % what)
    if SECRET_RE.search(value):
        raise Invalid("%s contains something that looks like a credential" % what)
    value = value.replace("<!--", "&lt;!--").replace("\r", "")
    value = re.sub(r"@(?=[A-Za-z0-9_])", "@\u200b", value)  # a mention notifies a person; none is allowed
    value = value.strip()
    return value if len(value) <= limit else value[:limit - 1].rstrip() + "…"


def clean_suggestion(value):
    """A suggested change is code and is posted unchanged inside a fence, or not at all."""
    if not isinstance(value, str) or not value.strip("\n"):
        return None
    if "```" in value or SECRET_RE.search(value) or len(value) > 4000:
        return None
    return value.strip("\n")


def clean_list(value, limit, what):
    if not isinstance(value, list):
        raise Invalid("%s is not a list" % what)
    return [clean_text(v, limit, what) for v in value[:MAX_LIST] if isinstance(v, str) and v.strip()]


def validate(review, commentable):
    """The model's answer, checked and cleaned. `commentable`: path -> lines an inline comment may sit on.

    A comment on a line GitHub would refuse moves to outside_diff. Raises Invalid when the answer cannot
    be posted as a whole.
    """
    if not isinstance(review, dict):
        raise Invalid("the answer is not an object")
    stage = review.get("stage")
    if stage not in (1, 2):
        raise Invalid("stage is neither 1 nor 2")
    verdict = review.get("verdict")
    if stage == 2 and verdict not in VERDICTS:
        raise Invalid("stage 2 without a verdict")
    out = {
        "stage": stage,
        "verdict": verdict if stage == 2 else None,
        "closing": clean_text(review.get("closing", ""), 3000, "closing"),
        "summary_sentence": clean_text(review.get("summary_sentence", ""), 300, "summary_sentence"),
        "reply": clean_text(review.get("reply") or "", 1500, "reply"),
        "comments": [],
        "outside_diff": [],
        "earlier_points": [],
    }
    for key in ("guessed_conventions", "could_not_check", "run_notes", "working_map"):
        out[key] = clean_list(review.get(key, []), 400, key)

    def point(item, what):
        if not isinstance(item, dict):
            raise Invalid("%s entry is not an object" % what)
        path, line = item.get("path"), item.get("line")
        if not isinstance(path, str) or not path or len(path) > 300 or "\n" in path or "`" in path:
            raise Invalid("%s has a bad path" % what)
        if not isinstance(line, int) or isinstance(line, bool) or line < 0:
            raise Invalid("%s has a bad line" % what)
        return path, line

    inline = review.get("comments", [])
    outside = review.get("outside_diff", [])
    if not isinstance(inline, list) or not isinstance(outside, list):
        raise Invalid("comments is not a list")
    if len(inline) + len(outside) > MAX_COMMENTS:
        raise Invalid("more than %d comments" % MAX_COMMENTS)
    for is_inline, item in [(True, i) for i in inline] + [(False, i) for i in outside]:
        path, line = point(item, "a comment")
        if item.get("severity") not in SEVERITIES:
            raise Invalid("a comment has no severity")
        entry = {"path": path, "line": line, "severity": item["severity"],
                 "body": clean_text(item.get("body", ""), 700, "a comment")}
        if not entry["body"]:
            raise Invalid("a comment is empty")
        if is_inline and line in commentable.get(path, ()):
            entry["suggestion"] = clean_suggestion(item.get("suggestion"))
            out["comments"].append(entry)
        else:
            out["outside_diff"].append(entry)
    earlier = review.get("earlier_points", [])
    if not isinstance(earlier, list):
        raise Invalid("earlier_points is not a list")
    for item in earlier[:MAX_LIST]:
        path, line = point(item, "an earlier point")
        if item.get("status") not in ("resolved", "answered", "open", "declined"):
            raise Invalid("an earlier point has no status")
        out["earlier_points"].append({"status": item["status"], "path": path, "line": line,
                                      "what": clean_text(item.get("what", ""), 120, "an earlier point")})
    counts = count(out)
    still_open = any(p["status"] == "open" for p in out["earlier_points"])
    if stage == 1 and not counts["must"] and not still_open:
        raise Invalid("stage 1 without an open must")
    return out


def count(review):
    counts = dict.fromkeys(SEVERITIES, 0)
    for c in review["comments"] + review["outside_diff"]:
        counts[c["severity"]] += 1
    return counts


def counts_text(counts, sep=" · "):
    parts = ["%d %s" % (counts[s], s) for s in SEVERITIES if counts[s]]
    return sep.join(parts) if parts else "no comments"


# ---------------------------------------------------------------------------------------------- compose


def compose_body(review, context, cfg, slack_ts):
    """The review's body on GitHub. Only the parts between the fixed texts come from the model."""
    parts = []
    rnd = context["round"]
    if review.get("reply") and context.get("requested_by"):
        parts.append("**In reply to `%s`:** %s" % (context["requested_by"], review["reply"]))
    if review["earlier_points"]:
        lines = ["**Round %d: earlier points**" % rnd]
        for p in review["earlier_points"]:
            lines.append("- %s: `%s:%d` %s" % (p["status"], p["path"], p["line"], p["what"]))
        parts.append("\n".join(lines))
    if review["stage"] == 1:
        opening = "@%s, this PR is waiting on you: %s." % (context["author"], counts_text(count(review), ", "))
        parts.append(opening + ("\n\n" + review["closing"] if review["closing"] else ""))
    else:
        parts.append(review["closing"] or "Verdict: %s." % review["verdict"])
    if review["outside_diff"]:
        lines = ["**Outside the diff**"]
        for c in review["outside_diff"]:
            lines.append("- `%s:%d` %s: %s" % (c["path"], c["line"], c["severity"], c["body"]))
        parts.append("\n".join(lines))
    if review["stage"] == 1:
        parts.append(HOW_TO_RESPOND)
    parts.append("---\n_Automated review by the review gate, run by `%s`. Answers are read in the next round, not "
                 "before; ask for one as described above. Generated by "
                 "[Claude Code](https://claude.ai/code)_" % cfg["operator_github"])
    parts.append("<!-- caroline-gate round=%d head=%s slack_ts=%s -->" % (rnd, context["head"], slack_ts or "none"))
    return "\n\n".join(parts)


def compose_comments(review):
    out = []
    for c in review["comments"]:
        body = "%s: %s" % (c["severity"], c["body"])
        if c.get("suggestion"):
            body += "\n\n```suggestion\n%s\n```" % c["suggestion"]
        out.append({"path": c["path"], "line": c["line"], "side": "RIGHT", "body": body})
    return out


def outcome(review, context):
    """(Slack mark, words)."""
    own = context["author_is_maintainer"]
    if review["stage"] == 1:
        return ":red_circle:", "Waiting for author (the maintainer)" if own else "Waiting for author"
    table = {
        "READY": (":large_green_circle:", "Ready to merge" if own else "Ready for maintainer"),
        "DECIDE": (":large_yellow_circle:", "His to decide" if own else "Maintainer to decide"),
        "REWORK": (":red_circle:", "Rework" if own else "Rework, to maintainer"),
        "SPLIT": (":scissors:", "Split" if own else "Split, to maintainer"),
        "BLOCKED": (":no_entry:", "Blocked"),
    }
    return table[review["verdict"]]


# ---------------------------------------------------------------------------------------------- Slack


def slack_escape(text):
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("@\u200b", "@")
    return re.sub(r"\*\*(.+?)\*\*", r"*\1*", text)  # Markdown bold is Slack's single asterisk


class Slack:
    """Posts as the bot, to one channel and, for the two fixed notifications, to one person."""

    def __init__(self, token, channel):
        self.token, self.channel = token, channel
        self.failed = None

    @property
    def on(self):
        return bool(self.token and self.channel and not self.failed)

    def _call(self, method, payload):
        req = urllib.request.Request("https://slack.com/api/" + method, data=json.dumps(payload).encode(),
                                     method="POST")
        req.add_header("Content-Type", "application/json; charset=utf-8")
        req.add_header("Authorization", "Bearer " + self.token)
        for attempt in (1, 2):
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    answer = json.loads(resp.read())
                if answer.get("ok"):
                    return answer
                error = answer.get("error", "unknown error")
            except (urllib.error.URLError, ValueError, OSError) as e:
                error = str(e)
            if attempt == 1:
                time.sleep(int(os.environ.get("SLACK_RETRY_SECONDS", "30")))
        self.failed = error
        print("Slack %s failed: %s" % (method, error))
        return None

    def post(self, text, thread_ts=None, channel=None):
        if not self.on:
            return None
        payload = {"channel": channel or self.channel, "text": text, "unfurl_links": False, "unfurl_media": False}
        if thread_ts:
            payload["thread_ts"] = thread_ts
        answer = self._call("chat.postMessage", payload)
        return answer and answer.get("ts")

    def update(self, ts, text):
        if self.on and ts:
            self._call("chat.update", {"channel": self.channel, "ts": ts, "text": text})


def parse_slack_map(text):
    out = {}
    for entry in re.split(r"[,;\s]+", (text or "").replace('"', "").replace("'", "")):
        if "=" in entry:
            key, value = entry.split("=", 1)
            if key and re.fullmatch(r"[UW][A-Z0-9]+", value):
                out[key.lower()] = value
    return out


def pr_link(context, title):
    return "*<https://github.com/%s/pull/%d|#%d %s>* · `%s`" % (
        context["repo"], context["pr"], context["pr"], slack_escape(title), context["author"])


def bullets(items):
    return "\n\n".join("• " + slack_escape(i) for i in items)


def split_message(title, text, limit=2500):
    """[messages], cut between items (blank lines), numbered when there is more than one."""
    chunks, current = [], ""
    for item in text.split("\n\n"):
        if current and len(current) + len(item) + 2 > limit:
            chunks.append(current)
            current = item
        else:
            current = current + "\n\n" + item if current else item
    chunks.append(current)
    if len(chunks) == 1:
        return ["*%s*\n%s" % (title, chunks[0])]
    return ["*%s (%d of %d)*\n%s" % (title, i + 1, len(chunks), c) for i, c in enumerate(chunks)]


# ---------------------------------------------------------------------------------------------- post


def set_labels(gh, number, add, remove):
    for name in remove:
        gh.call("DELETE", "issues/%d/labels/%s" % (number, urllib.request.quote(name, safe="")))
    if add:
        status, parsed, _ = gh.call("POST", "issues/%d/labels" % number, {"labels": add})
        if status not in (200, 201):
            print("adding labels %s: %s %s" % (add, status, (parsed or {}).get("message")))


def post_review(gh, number, context, review, cfg, slack_ts):
    """The review's html_url. Sent once; a refusal over a comment's position is retried once with every
    comment moved to the body."""
    for attempt in (1, 2):
        payload = {"commit_id": context["head"], "event": "COMMENT",
                   "body": compose_body(review, context, cfg, slack_ts), "comments": compose_comments(review)}
        status, parsed, _ = gh.call("POST", "pulls/%d/reviews" % number, payload)
        if status in (200, 201):
            return parsed["html_url"]
        if status == 422 and attempt == 1 and review["comments"]:
            print("GitHub refused the review (422), moving the inline comments to the body")
            review["outside_diff"] += [{k: c[k] for k in ("path", "line", "severity", "body")}
                                       for c in review["comments"]]
            review["comments"] = []
            continue
        raise RuntimeError("posting the review: %s %s" % (status, json.dumps(parsed)[:500]))


def notify_author(context, title, cfg, slack_map, notify_on):
    """(run note, summary warning or None, message to send or None)."""
    login, uid = context["author"], str(context["author_id"])
    member = slack_map.get(uid) or slack_map.get(login.lower())
    link = "<https://github.com/%s/pull/%d|#%d %s>" % (context["repo"], context["pr"], context["pr"],
                                                      slack_escape(title))
    if not member:
        warning = ":warning: No Slack match for `%s` (GitHub id `%s`), author not notified" % (login, uid)
        text = (":warning: No Slack match for GitHub user `%s` (id `%s`), author of %s, which is waiting for author "
                "input.\nAdd `%s=<their Slack member ID>` to GITHUB_SLACK_MAP." % (login, uid, link, uid))
        return warning + ", the operator was told", warning, (cfg["operator_slack_id"], text)
    if not notify_on:
        return "Would notify `%s` (Slack `%s`); author messages are switched off" % (login, member), None, None
    text = (":bell: Your pull request %s on %s has review comments waiting for your input.\nPlease answer on the "
            "pull request. This is an automatic notification and replies here are not read."
            % (link, context["repo"].split("/")[-1]))
    return "Author notified: `%s` (Slack `%s`)" % (login, member), None, (member, text)


def cmd_post():
    cfg = load_config()
    repo = os.environ["GITHUB_REPOSITORY"]
    number = int(os.environ["PR_NUMBER"])
    app_slug = os.environ.get("APP_SLUG", "")
    gh = GitHub(repo, os.environ["GH_TOKEN"])
    slack = Slack(os.environ.get("SLACK_BOT_TOKEN"), os.environ.get("SLACK_CHANNEL"))
    raw, context = fetch(gh, number, cfg, app_slug)
    pr = raw["pr"]
    title = pr["title"]
    context.update(repo=repo, author_id=pr["user"]["id"], requested_by=None)
    if os.environ.get("COMMENT_ID"):
        status, comment, _ = gh.call("GET", "issues/comments/%s" % os.environ["COMMENT_ID"])
        if status == 200:
            context["requested_by"] = comment["user"]["login"]
    thread = (context["previous"] or {}).get("slack_ts")
    rnd = context["round"]
    prefix = "Round %d · " % rnd if rnd > 1 else ""
    decision = os.environ.get("DECISION")
    reason = os.environ.get("REASON", "")

    def report(text):
        """One line about this pull request: in its thread when it has one, else a message of its own."""
        if thread:
            slack.post(text, thread_ts=thread)
        else:
            slack.post("%s\n%s" % (pr_link(context, title), text))

    if decision == "hold":
        set_labels(gh, number, [cfg["label_held"]], [])
        report(":raised_hand: _Held, not reviewed: %s. A maintainer's `/review` comment starts it._"
               % slack_escape(reason))
        return 0
    set_labels(gh, number, [], [cfg["label_held"]])
    if os.environ.get("NOTHING_CHANGED") == "true":
        prev = context["previous"] or {}
        report("*Round %d*: nothing has changed since round %s (head `%s`), not reviewed again"
               % (rnd, prev.get("round", "?"), context["head"][:8]))
        return 0
    if os.environ.get("REVIEW_RESULT") != "success" or not os.path.exists(os.environ.get("REVIEW_FILE", "")):
        report(":warning: *%sThe review did not finish* (the review job: %s). Nothing was posted on the PR."
               % (prefix, os.environ.get("REVIEW_RESULT", "no result")))
        return 1

    with open(os.environ["REVIEW_FILE"], encoding="utf-8") as f:
        handed = json.load(f)
    commits = {c["sha"] for c in raw["commits"]}
    try:
        if handed.get("pr") != number or handed.get("head") not in commits:
            raise Invalid("the answer is for another pull request or commit")
        commentable = {f["filename"]: right_side_lines(f.get("patch")) for f in raw["files"]}
        if handed["head"] != context["head"]:
            commentable = {}  # commits arrived during the round: the line numbers may no longer fit
        review = validate(handed.get("review"), commentable)
    except Invalid as e:
        report(":warning: *%sNot posted: the reviewer's answer failed the checks* (%s)." % (prefix, e))
        print("Invalid answer: %s" % e)
        return 1
    moved_on = handed["head"] != context["head"]
    context["head"] = handed["head"]

    mark, words = outcome(review, context)
    main_ts = thread
    if main_ts:
        slack.post(":hourglass_flowing_sand: *Round %d* posting" % rnd, thread_ts=main_ts)
    else:
        main_ts = slack.post("%s\n_:hourglass_flowing_sand: Review done, posting. This message becomes the "
                             "result._" % pr_link(context, title))

    url = post_review(gh, number, context, review, cfg, main_ts)
    counts = count(review)
    if review["stage"] == 1:
        labels = [cfg["label_waiting_for_author"]]
        set_labels(gh, number, labels, [cfg["label_ready_for_maintainer"]])
        request = None
    else:
        labels = [cfg["label_ready_for_maintainer"]]
        set_labels(gh, number, labels, [cfg["label_waiting_for_author"]])
        request = None
        if not context["author_is_maintainer"]:
            status, _, _ = gh.call("POST", "pulls/%d/requested_reviewers" % number,
                                   {"reviewers": [cfg["maintainer"]]})
            request = cfg["maintainer"] if status in (200, 201) else None
    print("Posted %s: round %d, stage %d, %s" % (url, rnd, review["stage"], counts_text(counts, ", ")))

    # Slack: the details first, then the summary on the main message.
    note, warning, message = "Author notification: not due", None, None
    if review["stage"] == 1:
        slack_map = parse_slack_map(os.environ.get("GITHUB_SLACK_MAP"))
        notify_on = os.environ.get("NOTIFY_AUTHORS", "").strip().strip("\"'").lower() in ("true", "on")
        note, warning, message = notify_author(context, title, cfg, slack_map, notify_on)
    posted = "<%s|review on GitHub> · label `%s`" % (url, labels[0])
    if request:
        posted += " · review request to `%s`" % request
    closing = "\n".join("> " + slack_escape(l) for l in (review["closing"] or "(no closing text)").splitlines())
    if review["reply"]:
        closing = "> *In reply to `%s`:* %s\n%s" % (context["requested_by"], slack_escape(review["reply"]), closing)
    slack.post("*%sPosted on the PR*\n%s\n%s" % (prefix, posted, closing), thread_ts=main_ts)
    marks = {"must": ":red_circle: *must*", "question": ":grey_question: *question*",
             "should": ":large_blue_circle: *should*"}
    every = sorted(review["comments"] + review["outside_diff"], key=lambda c: SEVERITIES.index(c["severity"]))
    if every:
        text = "\n\n".join("%s · `%s:%d` %s" % (marks[c["severity"]], os.path.basename(c["path"]), c["line"],
                                                slack_escape(" ".join(c["body"].split()[:15]))) for c in every)
        for part in split_message("%sComments (%d)" % (prefix, len(every)), text):
            slack.post(part, thread_ts=main_ts)
    guessed = bullets(review["guessed_conventions"]) or "none"
    could_not = bullets(review["could_not_check"]) or "nothing named"
    slack.post("*%sGuessed conventions and limits*\n%s\n\n*Could not check*\n%s" % (prefix, guessed, could_not),
               thread_ts=main_ts)
    notes = [note]
    if os.environ.get("RUN_KIND") == "request":
        notes.append("Asked for by `%s` in a comment%s" % (
            context["requested_by"] or "?", ", from scratch" if os.environ.get("FROM_SCRATCH") == "true" else ""))
    notes.append("Head reviewed: `%s`, round %d" % (context["head"][:8], rnd))
    if moved_on:
        notes.append("Commits arrived during the round; the inline comments were moved to the review's body")
    run_notes = "• " + "\n\n• ".join(notes)
    if review["run_notes"]:
        run_notes += "\n\n" + bullets(review["run_notes"])
    slack.post("*%sRun notes*\n%s" % (prefix, run_notes), thread_ts=main_ts)
    if review["working_map"]:
        for part in split_message("%sTrial only: working map" % prefix, bullets(review["working_map"])):
            slack.post(part, thread_ts=main_ts)
    summary = "%s %s\n*%s* · %s\n%s\n_%d files, +%d/−%d · %s%s_" % (
        mark, pr_link(context, title), words, counts_text(counts), slack_escape(review["summary_sentence"]),
        pr.get("changed_files", 0), pr.get("additions", 0), pr.get("deletions", 0), cfg["prompt_version"],
        ", round %d" % rnd if rnd > 1 else "")
    if warning:
        summary += "\n" + warning
    slack.update(main_ts, summary)
    if message:
        slack.post(message[1], channel=message[0])
    if slack.failed:
        print("Slack post failed: %s" % slack.failed)
    return 0


# ---------------------------------------------------------------------------------------------- main


def set_outputs(values):
    path = os.environ.get("GITHUB_OUTPUT")
    lines = ["%s=%s" % (k, str(v).replace("\n", " ")) for k, v in values.items()]
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    print("\n".join(lines))


def cmd_decide():
    cfg = load_config()
    with open(os.environ["GITHUB_EVENT_PATH"], encoding="utf-8") as f:
        event = json.load(f)
    gh = GitHub(os.environ["GITHUB_REPOSITORY"], os.environ.get("GH_TOKEN"))
    out = decide(os.environ["GITHUB_EVENT_NAME"], event, cfg, gh, os.environ.get("APP_SLUG", ""))
    out["from_scratch"] = "true" if out["from_scratch"] else "false"
    set_outputs(out)


def main():
    commands = {"decide": cmd_decide, "fetch": cmd_fetch, "extract": cmd_extract, "post": cmd_post}
    if len(sys.argv) < 2 or sys.argv[1] not in commands:
        sys.exit("usage: review_gate.py decide|fetch|extract|post")
    sys.exit(commands[sys.argv[1]]() or 0)


if __name__ == "__main__":
    main()
