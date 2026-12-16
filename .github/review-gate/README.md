# The review gate

An automatic first review of a pull request, run by `.github/workflows/review-gate.yml`. It comments; it never
approves, merges, pushes or closes.

## How a review happens

1. **gate** decides whether a review may start.
   - A pull request by the owner or a collaborator is reviewed when it is opened or marked "Ready for review",
     and again whenever one of them comments `/review` on it.
   - A pull request by anyone else is held (label `review held`) until the owner or a collaborator comments
     `/review` on it. After that its author can ask for later rounds the same two ways, unless the pull request
     changes files under `.github/`, is larger than the limits in `config.json`, or has had its rounds for the day.
   - Drafts, closed pull requests, pull requests by bots and those labelled `skip-review` are left alone.
   - `/review from scratch`, from the owner or a collaborator, asks for a complete review in a later round.
   - A comment that speaks to the reviewer by name ("Caroline, please look at the locking again",
     "@caroline why is this a must?") counts as `/review`. The owner or a collaborator can point the reviewer at
     something or ask it a question that way; from anyone else such a comment is a request for a round, and only
     a question about the reviewer's own comments is answered. The names are in `config.json`.
2. **review** runs the reviewer: Claude Code with instructions from a private repository, on a checkout of the base commit with the pull
   request's files beside it as plain files. It can read files and run `git diff`, `git log`, `git show`,
   `git ls-tree`, `git blame` and `git merge-base`, and nothing else. Its GitHub token is read-only. Its answer is
   one JSON object (`schema.json`), handed to the next job encrypted, because artifacts of a public repository
   are public and the answer holds notes meant for the maintainers.
3. **post** is `review_gate.py post`, with no model in it. It checks the answer (`validate`) and posts it as the
   review gate's GitHub App: one review of type "Comment" with inline comments, the label `waiting for author` or
   `ready for maintainer`, a review request to the maintainer when the pull request is somebody else's and ready
   for him, and a report in Slack. An answer that fails the checks is not posted.

Nothing from a pull request is executed, in any job. The workflow runs from the default branch for every pull
request, also one from a fork.

## What the reviewer checks

The reviewer's full instructions are not public, so that an attack on it cannot be rehearsed. What it holds a
pull request to:

- The repository is the rule book: its documentation, what its CI enforces, and how its existing code does the
  same kind of thing. A convention the reviewer only guessed never blocks a pull request.
- The review gate's principles:
  - CI is green. A violation CI reports in a touched file is the pull request's to fix.
  - A change in behaviour comes with the test that shows it, where the tests cover that piece, and with the
    documentation that describes it.
  - One concern per pull request. No binaries, generated files or leftovers.
  - Every addition has a user today.
  - No secrets.
- Does it still work on another person's machine, a second time without a restart, with two of the same thing
  at once, when an input is missing or late, and when started the way it is shipped?

A comment marked **must** is something that breaks or goes against a written rule. **should** is an improvement
the author may decline. **question** asks why something lives where it does. While a must is open the pull
request waits on its author; after that it goes to the maintainer with a verdict.

## What it needs

Environment `review-gate-model`, deployment branches limited to the default branch:

| secret | what |
|---|---|
| `CLAUDE_CODE_OAUTH_TOKEN` | pays for the reviewer; from `claude setup-token` |
| `REVIEW_GATE_CONFIG_KEY` | read-only deploy key of the private repository named in `config.json` (`private_repo`), which holds `prompt.md` and `reviewer.json` (model and Claude Code version) |

Environment `review-gate-post`, deployment branches limited to the default branch:

| secret | what |
|---|---|
| `REVIEW_GATE_APP_PRIVATE_KEY` | the GitHub App's private key (`.pem`) |
| `REVIEW_GATE_ARTIFACT_PRIVATE_KEY` | decrypts the reviewer's answer; `openssl genrsa 3072` |
| `REVIEW_GATE_SLACK_BOT_TOKEN` | optional; without it nothing goes to Slack |
| `REVIEW_GATE_GITHUB_SLACK_MAP` | optional; who is who, as `githubUserId=SlackMemberId, ...`. A secret, because it ties GitHub accounts to people |

Repository variables:

| variable | what |
|---|---|
| `REVIEW_GATE_APP_CLIENT_ID` | the GitHub App's client id (its numeric id in `REVIEW_GATE_APP_ID` works too) |
| `REVIEW_GATE_APP_SLUG` | the app's name as in its address, `github.com/apps/<slug>` |
| `REVIEW_GATE_ARTIFACT_PUBLIC_KEY` | the public half of the artifact key; `openssl rsa -pubout` |
| `REVIEW_GATE_SLACK_CHANNEL` | optional; the channel's id |
| `REVIEW_GATE_NOTIFY_AUTHORS` | optional; `true` sends an author one Slack message when their pull request waits on them |

An Actions policy (Settings, Actions, Policies) that allows the events `pull_request_target` and `issue_comment`
for `.github/workflows/review-gate.yml`. Since 2 December 2026 GitHub blocks `pull_request_target` in public
repositories that have no such policy, and the workflow then ends in "startup failure" when a pull request is
opened or marked ready. `/review` comments work without the policy.

The GitHub App needs "Pull requests: read and write" and "Issues: read and write" on this repository, and
nothing else.

## Tests

`tests/test_review_gate.py` covers the decisions and the checks. The workflow itself can only be tried where
it is on the default branch.
