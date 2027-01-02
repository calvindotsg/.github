#!/usr/bin/env python3
"""Tests for scripts/setup-repo.sh against a stand-in `gh`. No network and no real repository is used.

    python3 scripts/test-setup-repo.py

The stand-in answers each endpoint from a table and records every call, so a case can say what was written and what
was not. It runs the script's own --jq filters with the real `jq`, which has to be on PATH. What it cannot show is
whether GitHub accepts the payload: only a run against a real repository does.
"""

import json
import os
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
TOOL = Path(sys.argv[sys.argv.index("--tool") + 1]) if "--tool" in sys.argv else HERE / "setup-repo.sh"
FAILS = []
LINES = threading.local()   # each section's own output, printed whole
SECTIONS = []
REPO = "someone/thing"
ROOT = f"repos/{REPO}"
PROTECTION = f"{ROOT}/branches/main/protection"

GH = r'''#!/usr/bin/env python3
import json, os, subprocess, sys
args, d = sys.argv[1:], os.environ["GH_STUB"]
method = args[args.index("--method") + 1] if "--method" in args else "GET"
body = sys.stdin.read() if "--input" in args else None
with open(d + "/calls", "a") as f:
    f.write(json.dumps({"args": args, "method": method, "body": body}) + "\n")
if args[0] != "api":
    print(json.load(open(d + "/routes"))["pr list"] if args[:2] == ["pr", "list"] else "")
    sys.exit(0)
path = next(a for i, a in enumerate(args[1:], 1)
            if not a.startswith("-") and args[i - 1] not in ("--method", "--jq", "--input", "-F", "-f"))
routes = json.load(open(d + "/routes"))
status, answer = (204, None) if method != "GET" else routes.get(path.split("?")[0], [404, {"message": "Not Found"}])
if status == 0:
    sys.exit("error connecting to api.github.com")
if "-i" in args:
    print(f"HTTP/2.0 {status} X\r\nContent-Type: application/json\r\n\r")
text = json.dumps(answer)
if status >= 400:
    if "--silent" not in args:
        print(text)          # gh prints an error body to stdout
    sys.exit(f"gh: HTTP {status}")
if "--jq" in args:
    p = subprocess.run(["jq", "-r", args[args.index("--jq") + 1]], input=text, text=True, capture_output=True)
    sys.stdout.write(p.stdout)
    sys.stderr.write(p.stderr)
    sys.exit(p.returncode)
if "--silent" not in args:
    print(text)
'''

META = {"visibility": "public", "archived": False, "fork": False, "default_branch": "main"}
GOOD = {
    ROOT: [200, META],
    f"{ROOT}/branches/main": [200, {"name": "main"}],
    f"{ROOT}/actions/permissions/workflow": [200, {"can_approve_pull_request_reviews": False}],
    f"{ROOT}/contents/.github/dependabot.yml": [200, {"name": "dependabot.yml"}],
    f"{ROOT}/actions/workflows": [200, {"workflows": [{"name": "Dependabot Updates"}]}],
    "pr list": "3",
}
BASELINE = {"required_status_checks": None, "enforce_admins": True,
            "required_pull_request_reviews": {"required_approving_review_count": 0}, "restrictions": None,
            "allow_force_pushes": False, "allow_deletions": False}


def check(label, ok, detail=""):
    LINES.text.append(f"  {'ok  ' if ok else 'FAIL'} {label}" + ("" if ok else f"\n       got: {str(detail)[-900:]}"))
    if not ok:
        FAILS.append(label)


class Run:
    def __init__(self, routes=None, **env):
        with tempfile.TemporaryDirectory(prefix="setup-repo-") as d:
            (Path(d) / "gh").write_text(GH)
            (Path(d) / "gh").chmod(0o755)
            (Path(d) / "routes").write_text(json.dumps({**GOOD, **(routes or {})}))
            (Path(d) / "calls").touch()
            p = subprocess.run(["bash", str(TOOL), REPO], capture_output=True, text=True, timeout=60,
                               env={"PATH": f"{d}:{os.environ['PATH']}", "HOME": d, "GH_STUB": d, **env})
            self.calls = [json.loads(line) for line in (Path(d) / "calls").read_text().splitlines()]
        self.code, self.out = p.returncode, p.stdout + p.stderr
        self.writes = [c for c in self.calls if c["method"] != "GET" or c["args"][:2] == ["repo", "edit"]]
        put = [c["body"] for c in self.writes if c["method"] == "PUT" and PROTECTION in c["args"]]
        self.put = json.loads(put[0]) if put else None


def flag(value):
    return {"enabled": value}


def actors(user, team, app):
    return {"url": "u", "users_url": "u", "users": [{"login": user, "id": 1}], "teams": [{"slug": team, "name": "T"}],
            "apps": [{"slug": app, "name": "A"}]}


def section(title):
    def add(body):
        def run():
            LINES.text = [title]
            try:
                body()
            except Exception as e:   # a section that dies is a failure, and the others still run
                check("the section ran to its end", False, repr(e))
            return "\n".join(LINES.text)
        SECTIONS.append(run)
    return add


@section("-- branch protection (#48) --")
def _():
    r = Run()
    check("no protection yet: the baseline is written", r.code == 0 and r.put == BASELINE, r.put or r.out)
    existing = {
        "url": "u",
        "required_status_checks": {"url": "u", "strict": True, "contexts": ["test"], "checks": [{"context": "test", "app_id": 1}]},
        "enforce_admins": {"url": "u", "enabled": False},
        "required_pull_request_reviews": {
            "url": "u", "dismiss_stale_reviews": True, "require_code_owner_reviews": True, "require_last_push_approval": True,
            "required_approving_review_count": 2, "dismissal_restrictions": actors("dan", "leads", "bot"),
            "bypass_pull_request_allowances": actors("amy", "ops", "ci")},
        "restrictions": actors("pat", "core", "ship"),
        "required_signatures": {"url": "u", "enabled": False},
        **{k: flag(True) for k in ("required_linear_history", "block_creations", "required_conversation_resolution",
                                   "lock_branch", "allow_fork_syncing", "allow_force_pushes", "allow_deletions")}}
    r = Run({PROTECTION: [200, existing]})
    put = r.put or {}
    check("status checks are kept", put.get("required_status_checks") == {"strict": True, "contexts": ["test"]}, r.out)
    check("review rules are kept", put.get("required_pull_request_reviews") == {
        "required_approving_review_count": 2, "dismiss_stale_reviews": True, "require_code_owner_reviews": True,
        "require_last_push_approval": True,
        "dismissal_restrictions": {"users": ["dan"], "teams": ["leads"], "apps": ["bot"]},
        "bypass_pull_request_allowances": {"users": ["amy"], "teams": ["ops"], "apps": ["ci"]}}, put)
    check("push restrictions are kept",
          put.get("restrictions") == {"users": ["pat"], "teams": ["core"], "apps": ["ship"]}, put)
    for k in ("required_linear_history", "block_creations", "required_conversation_resolution", "lock_branch",
              "allow_fork_syncing"):
        check(f"{k} is kept", put.get(k) is True, put)
    check("the baseline's own three are still forced", (put.get("enforce_admins"), put.get("allow_force_pushes"),
                                                       put.get("allow_deletions")) == (True, False, False), put)
    plain = {"url": "u", "enforce_admins": flag(True), **{k: flag(False) for k in (
        "required_linear_history", "block_creations", "required_conversation_resolution", "lock_branch",
        "allow_fork_syncing", "allow_force_pushes", "allow_deletions")}}
    put = Run({PROTECTION: [200, plain]}).put or {}
    check("nothing extra set: nothing extra turned on",
          all(put.get(k) == v for k, v in BASELINE.items() if k != "required_pull_request_reviews")
          and not any(put.get(k) for k in plain if k not in ("url", "enforce_admins"))
          and put["required_pull_request_reviews"] == {
              "required_approving_review_count": 0, "dismiss_stale_reviews": False, "require_code_owner_reviews": False,
              "require_last_push_approval": False}, put)
    nobody = {**plain, "restrictions": {"users": [], "teams": [], "apps": []}}
    put = Run({PROTECTION: [200, nobody]}).put or {}
    check("'nobody may push' does not become 'no restriction'",
          put.get("restrictions") == {"users": [], "teams": [], "apps": []}, put)
    for status in (403, 500, 0):
        r = Run({PROTECTION: [status, {"message": "rate limit"}]})
        check(f"protection unreadable ({status or 'no response'}): refuses to write it",
              r.code == 1 and r.put is None and "REFUSING" in r.out, r.out)


@section("-- known before the first write (#50) --")
def _():
    for label, routes, env, want in (
            ("a typo in ACTIONS_MAY_OPEN_PRS", {}, {"ACTIONS_MAY_OPEN_PRS": "ye"}, "takes 'yes' or 'no'"),
            ("no main branch", {f"{ROOT}/branches/main": [404, {}]}, {}, "no branch named main"),
            ("main unreadable", {f"{ROOT}/branches/main": [403, {}]}, {}, "Could not read whether someone/thing has a main"),
            ("the Actions setting unreadable", {f"{ROOT}/actions/permissions/workflow": [403, {}]}, {}, "ACTIONS_MAY_OPEN_PRS=yes|no"),
            ("metadata unreadable", {ROOT: [403, {}]}, {}, "Could not read whether someone/thing is public")):
        r = Run(routes, **env)
        check(f"{label}: stops with the reason, nothing written",
              r.code == 1 and want in r.out and not r.writes and "ABORTED" not in r.out, (r.writes, r.out))
    r = Run({ROOT: [200, {**META, "archived": True}]})
    check("an archived repo: exit 0, nothing written", r.code == 0 and "ARCHIVED" in r.out and not r.writes, r.out)
    r = Run({ROOT: [200, {**META, "default_branch": "dev"}]})
    check("another default branch is named, and main is protected", r.code == 0 and "'dev'" in r.out and r.put, r.out)

    def approve(run):
        return [a for c in run.writes for a in c["args"] if a.startswith("can_approve")]

    r = Run({f"{ROOT}/actions/permissions/workflow": [200, {"can_approve_pull_request_reviews": True}]})
    check("the Actions setting is preserved when not given", approve(r) == ["can_approve_pull_request_reviews=true"], r.out)
    r = Run({f"{ROOT}/actions/permissions/workflow": [403, {}]}, ACTIONS_MAY_OPEN_PRS="no")
    check("...and settled when given, readable or not",
          r.code == 0 and approve(r) == ["can_approve_pull_request_reviews=false"], r.out)
    r = Run({ROOT: [200, {**META, "visibility": "private"}]})
    check("a private repo skips the two public-only steps",
          r.code == 0 and not any("vulnerability-reporting" in " ".join(c["args"]) or c["method"] == "PATCH" for c in r.writes), r.out)


@section("-- the report never reads a failure as absence (#60) --")
def _():
    CONFIG = f"{ROOT}/contents/.github/dependabot.yml"
    r = Run({CONFIG: [404, {}]})
    check("no dependabot.yml: says so", "version updates are not configured" in r.out, r.out)
    for status in (403, 0):
        r = Run({CONFIG: [status, {"message": "rate limit"}]})
        check(f"dependabot.yml unreadable ({status or 'no response'}): unknown, never 'not configured'",
              "could not read .github/dependabot.yml" in r.out and "are not configured" not in r.out and r.code == 0, r.out)
    r = Run({f"{ROOT}/actions/workflows": [403, {}]})
    check("workflow runs unreadable: liveness unknown", "update runs seen: ?" in r.out and "Could not determine" in r.out, r.out)
    check("bot PR count under the cap", "bot PRs seen: 3" in Run().out)
    check("...and at the cap, said to be one", "bot PRs seen: 100 or more" in Run({"pr list": "100"}).out)
    r = Run({"pr list": "0", f"{ROOT}/actions/workflows": [200, {"workflows": []}]})
    check("no run and no bot PR: the warning", "No bot pull request has ever" in r.out, r.out)
    r = Run({ROOT: [200, {**META, "fork": True}]})
    check("a fork: the Enable warning", "THIS IS A FORK" in r.out, r.out)
    r = Run({ROOT: [200, {**META, "template_repository": {"full_name": "someone/tpl"}}]})
    check("a template source is named", "Detected template source: someone/tpl" in r.out, r.out)
    r = Run({ROOT: [200, {**META, "template_repository": {"full_name": "a b"}}]})
    check("...an odd one reads as unknown", "Could not read whether someone/thing came from a template" in r.out, r.out)
    check("...and none prints nothing", "template" not in Run().out.split("Dependabot version updates")[1])


@section("-- one metadata call (#66) --")
def _():
    r = Run()
    check("repos/OWNER/REPO is read once", sum(ROOT in c["args"] and c["method"] == "GET" for c in r.calls) == 1, r.calls)


with ThreadPoolExecutor(max_workers=4) as pool:
    for text in pool.map(lambda run: run(), SECTIONS):
        print(text, flush=True)
print(f"\n{len(FAILS)} failed")
sys.exit(1 if FAILS else 0)
