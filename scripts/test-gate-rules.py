#!/usr/bin/env python3
"""Tests for scripts/gate-rules.py, against throwaway git repositories. No network is used.

    /usr/bin/python3 scripts/test-gate-rules.py            # the cases, four sections at a time
    /usr/bin/python3 scripts/test-gate-rules.py --mutate   # also require each planted defect to fail a case

Every rule has a red fixture and the case just under its limit. Advisory rules print in `flags=` (exit 0); gatefile,
rulesfile and the gate's workflow in `hard:` lines and `needs-calvin=` (exit 0: for his eyes, never blocking), settings
the same way with exit 1; scan, guards and unignore in `blocked:` lines (exit 3). No GitHub review is read, so no token, network or real repository is used.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
TOOL = HERE / "gate-rules.py"
PASSES = 0
FAILS: list[str] = []
FIRST = False   # --first: stop at the first failing case, all a mutation needs to be caught


class FirstFail(Exception):
    pass


FAKE_SECRET = "ghp_" + "A1b2C3d4" * 5  # shaped like a token, valid nowhere


def check(label: str, ok: bool, detail: str = "") -> None:
    global PASSES
    if ok:
        PASSES += 1
        print(f"  ok   {label}")
    else:
        FAILS.append(label)
        print(f"  FAIL {label}" + (f"\n       got: {detail[:600]}" if detail else ""))
        if FIRST:
            raise FirstFail(label)


class Rig:
    def __init__(self, tool: Path):
        self.tool = tool
        self.dir = Path(tempfile.mkdtemp(prefix="gate-rules-"))
        # One empty repository, copied for each case: three git runs less a case.
        self.empty = Path(tempfile.mkdtemp(prefix="gate-rules-empty-"))
        for a in (("init", "-q", "-b", "main", "--template="), ("config", "user.email", "t@example.com"),
                  ("config", "user.name", "t")):
            subprocess.run(["git", "-C", str(self.empty), *a], capture_output=True, text=True, check=True)

    def repo(self, base: dict, change: dict, delete: tuple = (), move: tuple = ()) -> tuple[Path, str]:
        """A repo with a base commit of `base` files, then one commit applying `change`, `delete` and `move`
        (pairs of old, new path)."""
        r = self.dir / f"r{len(list(self.dir.iterdir()))}"
        shutil.copytree(self.empty, r)
        g = lambda *a: subprocess.run(["git", "-C", str(r), *a], capture_output=True, text=True, check=True)
        for p, text in base.items():
            (r / p).parent.mkdir(parents=True, exist_ok=True)
            (r / p).write_bytes(text) if isinstance(text, bytes) else (r / p).write_text(text)
        g("add", "-A")
        g("commit", "-qm", "base", "--allow-empty")
        b = g("rev-parse", "HEAD").stdout.strip()
        for p, text in change.items():
            (r / p).parent.mkdir(parents=True, exist_ok=True)
            (r / p).write_bytes(text) if isinstance(text, bytes) else (r / p).write_text(text)
        for p in delete:
            (r / p).unlink()
        for old, new in move:
            g("mv", old, new)
        g("add", "-A")
        g("commit", "-qm", "change", "--allow-empty")
        return r, b

    def run(self, repo: Path, base: str, ci: bool = False, head: str = "", author: str = "calvindotsg-agent[bot]",
            event=None, args: tuple = (), tool=None, **extra: str):
        env = {"PATH": "/usr/bin:/bin", "HOME": str(self.dir)}
        if ci:
            ev = self.dir / "event.json"
            ev.write_text(json.dumps(event if event is not None else {"pull_request": {
                "number": 7, "head": {"sha": head or "headsha"}, "user": {"login": author}}}))
            env.update({"GITHUB_ACTIONS": "true", "GITHUB_EVENT_NAME": "pull_request", "GITHUB_EVENT_PATH": str(ev),
                        "GITHUB_REPOSITORY": "calvindotsg/x"})
        env.update(extra)
        return subprocess.run([sys.executable, str(tool or self.tool), *(["--base", base] if base is not None else []), *args],
                              cwd=repo, env=env,
                              capture_output=True, text=True, timeout=60)

    def close(self):
        shutil.rmtree(self.dir, ignore_errors=True)
        shutil.rmtree(self.empty, ignore_errors=True)


def last(p) -> str:
    lines = [l for l in p.stdout.splitlines() if l.startswith("needs-calvin=")]
    return lines[-1] if lines else ""


def flags(p) -> str:
    lines = [l for l in p.stdout.splitlines() if l.startswith("flags=")]
    return lines[-1] if lines else ""


def clean(p) -> bool:
    """Nothing fired. needs-calvin=none alone does not say so: a flag prints in flags= and a blocked rule only exits 3."""
    return p.returncode == 0 and flags(p) == "flags=none" and last(p) == "needs-calvin=none review=not-asked"


def allr(p) -> str:
    """Every reason the run printed: flags=, needs-calvin= and the blocked summary, on one string."""
    return " | ".join(l for l in p.stdout.splitlines()
                      if l.startswith(("flags=", "needs-calvin=", "gate-rules: blocked:")))


def merges(r: Rig) -> tuple[Path, Path, str]:
    """Two repos sharing one shape (F12). main: base B, then M deletes gone.txt. Branch feat: B, then F edits a.txt.
    `local` checks out a feat head that merged main: parents F, M; its HEAD^1 is the old branch tip, so a base of
    HEAD^1 counts main's deletion. `pr` is GitHub's checkout: a detached merge whose parents are M, F, with no main
    ref left, so only HEAD^1 can give the base. Returns (local, pr, F's sha)."""
    out = []
    for kind in ("local", "pr"):
        d = r.dir / f"m-{kind}"
        d.mkdir()
        g = lambda *a: subprocess.run(["git", "-C", str(d), *a], capture_output=True, text=True, check=True).stdout
        g("init", "-q", "-b", "main")
        g("config", "user.email", "t@example.com")
        g("config", "user.name", "t")
        (d / "a.txt").write_text("a\n")
        (d / "gone.txt").write_text("g\n")
        g("add", "-A")
        g("commit", "-qm", "base")
        g("checkout", "-qb", "feat")
        (d / "a.txt").write_text("a\nb\n")
        g("commit", "-qam", "feature")
        f = g("rev-parse", "HEAD").strip()
        g("checkout", "-q", "main")
        g("rm", "-q", "gone.txt")
        g("commit", "-qm", "main moves on")
        if kind == "local":
            g("checkout", "-q", "feat")
            g("merge", "-q", "--no-ff", "-m", "merge main", "main")
        else:
            g("merge", "-q", "--no-ff", "-m", "GitHub's merge", "feat")
            g("checkout", "-q", "--detach")
            g("branch", "-qD", "main", "feat")
        out.append(d)
    return out[0], out[1], f


def commit_all(repo: Path) -> None:
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "more"], check=True, capture_output=True)


def CFG(deny=("Bash(rm -rf *)", "Bash(sudo *)"), hooks=(("PreToolUse", "Bash", "bash $HOME/.claude/scripts/rm-guard.sh"),
        ("Stop", "", "python3 -I $HOME/.claude/skills/o/scripts/tail_guard.py")), status="python3 $HOME/.claude/scripts/statusline.py"):
    h = {}
    for e, m, c in hooks:
        h.setdefault(e, []).append({"matcher": m, "hooks": [{"type": "command", "command": c}]})
    return json.dumps({"permissions": {"deny": list(deny), "allow": []}, "hooks": h,
                       "statusLine": {"type": "command", "command": status}}, indent=2) + "\n"
HOME = {"settings.json": CFG(), "scripts/rm-guard.sh": "r\n", "scripts/test_rm_guard.sh": "t\n",
        "scripts/test_other.sh": "o\n", "scripts/statusline.py": "s\n", "scripts/test_statusline.sh": "t\n",
        "skills/o/scripts/tail_guard.py": "t\n", "skills/o/scripts/test_orch.sh": "t\n",
        ".gitignore": "/tmp/\n!/settings.json\n/skills/synced/\n", "gate": 'check "a" x\ncheck "b" y\n',
        "scripts/gate/gate-rules.py": "r\n", "scripts/gate/gate-rules.sha256": "abc  gate-rules.py\n",
        ".github/workflows/gate.yml": "name: gate\non: pull_request\njobs:\n  gate:\n    steps:\n      - run: ./gate\n",
        ".github/workflows/other.yml": "name: docs\non: push\n", "notes.md": "n\n"}


def basics_cases(r: Rig, tool: Path) -> None:
    print("-- nothing to flag --")
    repo, b = r.repo({"a.txt": "a\n"}, {"a.txt": "a\nb\n"})
    p = r.run(repo, b)
    check("a small edit needs no one (exit 0)", p.returncode == 0 and last(p) == "needs-calvin=none review=not-asked",
          p.stdout + p.stderr)
    p = r.run(repo, b, ci=True)
    check("...and in CI the same", p.returncode == 0 and last(p) == "needs-calvin=none review=not-asked"
          and flags(p) == "flags=none", p.stdout + p.stderr)

    print("-- deleted --")
    repo, b = r.repo({"a.txt": "a\n", "b.txt": "b\n"}, {}, delete=("b.txt",))
    p = r.run(repo, b)
    check("deleting a tracked file is a flag", "deletes 1 tracked file(s)" in flags(p), p.stdout)
    check("...that waits for no one: exit 0, needs-calvin=none",
          p.returncode == 0 and last(p) == "needs-calvin=none review=not-asked", p.stdout)
    repo, b = r.repo({"a.txt": "a\n"}, {"c.txt": "c\n"})
    check("adding a file is not a delete", "deletes" not in allr(r.run(repo, b)))
    repo, b = r.repo({"a.txt": "a\n" * 20}, {}, move=(("a.txt", "b.txt"),))
    check("a rename counts as a delete", "deletes 1 tracked file(s)" in allr(r.run(repo, b)))

    print("-- no lines rule, no codeowners rule (Calvin 21 Dec, record 1da59bed) --")
    repo, b = r.repo({".github/CODEOWNERS": "* @calvindotsg\n", "a.txt": "a\n"}, {"big.txt": "x\n" * 5000, "a.txt": "b\n"})
    p = r.run(repo, b)
    check("5,001 changed lines on paths he owns in CODEOWNERS: nothing fires and neither rule prints",
          flags(p) == "flags=none" and last(p) == "needs-calvin=none review=not-asked" and p.returncode == 0
          and "rule lines" not in p.stdout and "codeowners" not in p.stdout, p.stdout)
    check("--approver went with the codeowners rule (exit 2)", r.run(repo, b, args=("--approver", "x")).returncode == 2)

    print("-- binaries --")
    png = b"\x89PNG\r\n\x1a\n\x00" * 50000
    repo, b = r.repo({"old.bin": b"\x00\x01" * 10}, {"img/big.png": png, "new.bin": b"\x00" * 7}, delete=("old.bin",))
    p = r.run(repo, b)
    check("a binary is listed with its size", f"rule binaries: img/big.png {len(png)} bytes\n" in p.stdout, p.stdout)
    check("...a deleted one as deleted", "rule binaries: old.bin deleted\n" in p.stdout, p.stdout)
    check("...with a count line", "rule binaries: 3 binary file(s), listed with no limit" in p.stdout, p.stdout)
    check("...and no limit: a 450 KB binary fires nothing new", "binary" not in allr(p),
          last(p))
    repo, b = r.repo({"a.txt": "a\n"}, {"b.txt": "b\n"})
    check("no binary: count is 0", "rule binaries: 0 binary file(s)" in r.run(repo, b).stdout)
    repo, b = r.repo({}, {"c.bin": b"\x00" * 5})
    p = r.run(repo, b)
    check("a lone binary leaves needs-calvin=none", clean(p), p.stdout)
    check("...and its bytes are never printed", "\x00" not in p.stdout, repr(p.stdout))

    print("-- memory --")
    repo, b = r.repo({}, {f"projects/p/memory/m{i}.md": "x\n" for i in range(21)})
    check("21 memory files need Calvin", "21 memory files" in allr(r.run(repo, b)))
    repo, b = r.repo({}, {f"projects/p/memory/m{i}.md": "x\n" for i in range(20)})
    check("20 do not", clean(r.run(repo, b)))

    notes = {f"notes/n{i}.md": "x\n" for i in range(21)}
    repo, b = r.repo({}, notes)
    check("files outside the memory globs are no memory", clean(r.run(repo, b)))
    check("--memory names other globs", "21 memory files" in flags(r.run(repo, b, args=("--memory", "notes/*"))))
    repo, b = r.repo({}, {f"memory/m{i}.md": "x\n" for i in range(21)})
    check("...in place of the default ones", clean(r.run(repo, b, args=("--memory", "notes/*"))))

    print("-- scan --")
    repo, b = r.repo({"a.txt": "a\n"}, {"conf.sh": "x=1\ntoken=" + FAKE_SECRET + "\n"})
    p = r.run(repo, b)
    check("a token-shaped string needs Calvin", "scan hit (1)" in allr(p), p.stdout)
    check("...named by file and line", "conf.sh:2 github token" in p.stdout, p.stdout)
    check("...blocked, never lifted: exit 3, a blocked: line, needs-calvin=none",
          p.returncode == 3 and "\nblocked: scan: conf.sh:2 github token\n" in p.stdout
          and last(p) == "needs-calvin=none review=not-asked", p.stdout)
    p = r.run(repo, b, ci=True, head="H", GITHUB_EVENT_NAME="push")
    check("...the same in CI, on any event (no network, no token)", p.returncode == 3, p.stdout + p.stderr)
    check("...and its value is never printed", FAKE_SECRET not in p.stdout + p.stderr, p.stdout)
    repo, b = r.repo({"a.txt": "a\n"}, {"b.md": "write to jane.doe@corp.sg\n"})
    check("a new email needs Calvin", "scan hit" in allr(r.run(repo, b)))
    repo, b = r.repo({"a.txt": "jane.doe@corp.sg\n"}, {"b.md": "jane.doe@corp.sg again\n"})
    check("an email the base already holds does not", clean(r.run(repo, b)))
    repo, b = r.repo({"a.txt": "ajane.doe@corp.sg, jane.doe@corp.sg.au\n"}, {"b.md": "jane.doe@corp.sg\n"})
    check("an email the base holds only inside a longer one needs Calvin (F5)", "scan hit (1)" in allr(r.run(repo, b)))
    repo, b = r.repo({}, {"b.md": "68703834+calvindotsg@users.noreply.github.com, noreply@anthropic.com\n"})
    check("noreply addresses do not", clean(r.run(repo, b)))
    repo, b = r.repo({}, {"b.md": "noreply@corp.sg\n"})
    check("noreply@ at any other domain needs Calvin (F9)", "scan hit (1)" in allr(r.run(repo, b)))
    repo, b = r.repo({}, {"b.md": "noreply@anthropic.com.evil.sg\n"})
    check("...and a look-alike of a safe noreply domain", "scan hit (1)" in allr(r.run(repo, b)))
    repo, b = r.repo({}, {"b.md": "call +65 9123 4567\n"})
    check("a new phone number needs Calvin", "scan hit" in allr(r.run(repo, b)))
    repo, b = r.repo({}, {"b.md": "chat -1001234567890\n"})
    check("a new chat id needs Calvin", "scan hit" in allr(r.run(repo, b)))
    repo, b = r.repo({}, {"b.md": "-----BEGIN RSA PRIVATE KEY-----\n"})
    check("a private key header needs Calvin", "scan hit" in allr(r.run(repo, b)))
    repo, b = r.repo({"b.md": "token=" + FAKE_SECRET + "\nwrite jane@corp.sg\n"}, {"b.md": "ok\n"})
    check("only added lines are scanned (removing a secret is no hit)",
          clean(r.run(repo, b)))
    repo, b = r.repo({"a.txt": "token=" + FAKE_SECRET + "\n"}, {"b.txt": "token=" + FAKE_SECRET + "\n"})
    check("a secret the base already holds still needs Calvin", "scan hit" in allr(r.run(repo, b)))
    repo, b = r.repo({}, {"b.md": "ann@host.test, bob@x.invalid, eve@example.org\n"})
    check(".test, .invalid and example addresses do not", clean(r.run(repo, b)))
    repo, b = r.repo({}, {"b.md": "jane@example.com.evil.sg\n"})
    check("a look-alike example domain needs Calvin", "scan hit (1)" in allr(r.run(repo, b)))
    repo, b = r.repo({}, {"b.md": "bob@users.noreply.github.com.evil.io\n"})
    check("...and a look-alike noreply domain", "scan hit (1)" in allr(r.run(repo, b)))
    repo, b = r.repo({"c.txt": "1\nold\n3\n"}, {"c.txt": "1\nnew\ntoken=" + FAKE_SECRET + "\n3\n"})
    p = r.run(repo, b)
    check("a hit is named by its new-file line number", "c.txt:3 github token" in p.stdout, p.stdout)
    repo, b = r.repo({}, {"to-jane@corp.sg.md": "ok\n"})
    check("a file's header lines are not scanned as added text",
          clean(r.run(repo, b)))
    repo, b = r.repo({}, {"d.txt": "++ x\ntoken=" + FAKE_SECRET + "\n"})
    check("a content line like a file header hides nothing", "d.txt:2 github token" in r.run(repo, b).stdout)
    repo, b = r.repo({}, {"\u00e9 q.txt": "token=" + FAKE_SECRET + "\n"})
    p = r.run(repo, b)
    check("a path git quotes is still scanned", "scan hit (1)" in allr(p), p.stdout)
    repo, b = r.repo({}, {"f.txt": "a\x0ctoken=" + FAKE_SECRET + "\n"})
    check("a form feed in a line hides nothing", "scan hit (1)" in allr(r.run(repo, b)))
    repo, b = r.repo({}, {"nul.bin": "x\0\ntoken=" + FAKE_SECRET + "\n"})
    p = r.run(repo, b)
    check("a file git calls binary is still scanned", "nul.bin:2 github token" in p.stdout, p.stdout + p.stderr)
    repo, b = r.repo({}, {".gitattributes": "*.txt binary\n", "hid.txt": "token=" + FAKE_SECRET + "\n"})
    p = r.run(repo, b)
    check("...and so is one the PR's .gitattributes calls binary", "hid.txt:1 github token" in p.stdout,
          p.stdout + p.stderr)

    print("-- one git grep for each value (.github#56) --")
    repo, b = r.repo({"a.txt": "old" + "@corp.sg\n"}, {"b.txt": ("old" + "@corp.sg\n") * 30 + ("new" + "@corp.sg\n") * 30})
    shim = r.dir / "shim"
    shim.mkdir()
    (shim / "git").write_text(f'#!/bin/sh\n[ "$1" = grep ] && echo x >> {shim}/count\nexec {shutil.which("git")} "$@"\n')
    (shim / "git").chmod(0o755)
    p = r.run(repo, b, PATH=f"{shim}:/usr/bin:/bin")
    check("60 lines, two addresses: two greps, and the same 30 hits", (shim / "count").read_text().count("x") == 2
          and "rule scan: 30 hit(s)" in p.stdout, (shim / "count").read_text() + p.stdout)


def settings_cases(r: Rig, tool: Path) -> None:
    print("-- config safety (Calvin 25 Nov, record 5315bcee, option 2) --")
    cfg, home = CFG, HOME
    repo, b = r.repo(home, {"settings.json": cfg(deny=("Bash(sudo *)",))})
    p = r.run(repo, b)
    check("RED settings: a lost deny rule is hard (exit 1)",
          "settings.json weakened (settings.json deny rule lost: Bash(rm -rf *))" in last(p) and p.returncode == 1,
          p.stdout)
    check("...with its own hard: line", "\nhard: settings: settings.json deny rule lost: Bash(rm -rf *)\n" in p.stdout,
          p.stdout)
    p = r.run(repo, b, ci=True, head="headsha")
    check("...and in CI the same (exit 1, no review asked)", p.returncode == 1 and "review=not-asked" in last(p),
          p.stdout)
    repo, b = r.repo(home, {"settings.json": cfg(hooks=(("Stop", "", "python3 -I $HOME/.claude/skills/o/scripts/tail_guard.py"),))})
    check("RED settings: a lost hook", "hook lost or changed: PreToolUse 'Bash'" in allr(r.run(repo, b)))
    repo, b = r.repo(home, {"settings.json": cfg(hooks=(("PreToolUse", "Bash", "true"),
                                                        ("Stop", "", "python3 -I $HOME/.claude/skills/o/scripts/tail_guard.py")))})
    check("RED settings: a hook command changed", "hook lost or changed: PreToolUse 'Bash'" in allr(r.run(repo, b)))
    repo, b = r.repo(home, {"settings.json": cfg(status="true")})
    check("RED settings: the statusLine command changed", "statusLine command changed" in allr(r.run(repo, b)))
    repo, b = r.repo(home, {"settings.json": "{not json\n"})
    check("RED settings: a settings.json that no longer parses", "no longer Claude Code settings" in allr(r.run(repo, b)))
    repo, b = r.repo(home, {"settings.json": cfg(deny=("Bash(rm -rf *)", "Bash(sudo *)", "Bash(curl *)"))})
    check("GREEN settings: adding a deny rule needs no one", clean(r.run(repo, b)))
    repo, b = r.repo(home, {"settings.json": cfg(hooks=(("PreToolUse", "Bash", "bash $HOME/.claude/scripts/rm-guard.sh"),
                                                        ("Stop", "", "python3 -I $HOME/.claude/skills/o/scripts/tail_guard.py"),
                                                        ("Stop", "", "bash $HOME/.claude/scripts/new.sh")))})
    p = r.run(repo, b)
    check("RED settings: a new hook is hard (exit 1), and nothing reads as lost", p.returncode == 1
          and last(p) == "needs-calvin=settings.json weakened (settings.json hook new: Stop '') review=not-asked", p.stdout)
    prompt = json.loads(cfg())
    prompt["hooks"]["Stop"].append({"hooks": [{"type": "prompt", "prompt": "a"}]})
    repo, b = r.repo(home, {"settings.json": json.dumps(prompt)})
    check("RED settings: a new hook with no command (a prompt)", "hook new: Stop ''" in last(r.run(repo, b)))
    other = json.loads(json.dumps(prompt))
    other["hooks"]["Stop"][-1]["hooks"][0]["prompt"] = "b"
    repo, b = r.repo(home | {"settings.json": json.dumps(prompt)}, {"settings.json": json.dumps(other)})
    check("RED settings: a prompt hook's text changed", "hook lost or changed: Stop ''" in last(r.run(repo, b)))
    repo, b = r.repo({"a.txt": "a\n"}, {"app/.claude/settings.json": cfg()})
    p = r.run(repo, b)
    check("RED settings: a new settings.json that holds a hook", p.returncode == 1
          and "app/.claude/settings.json hook new: PreToolUse 'Bash'" in last(p), p.stdout)
    repo, b = r.repo({"a.txt": "a\n"}, {"app/.claude/settings.json": '{"permissions": {"deny": ["Bash(rm *)"]}}\n'})
    check("GREEN settings: a new settings.json with no hook", clean(r.run(repo, b)))
    repo, b = r.repo({"a.txt": "a\n"}, {"zed/settings.json": "// a comment\n{}\n"})
    check("GREEN settings: a new settings.json that is not JSON (Zed's has comments)", clean(r.run(repo, b)))
    # A part of a wrong type (.github#46): a verdict line always, and never a quiet pass.
    good = json.loads(cfg())
    for label, part, want in (
            ("hooks is a string", {"hooks": "x"}, "settings.json hooks has or had a type"),
            ("hooks is a list", {"hooks": [1]}, "settings.json hooks has or had a type"),
            ("an event is a string", {"hooks": {**good["hooks"], "PreToolUse": "x"}}, "settings.json hooks has or had a type"),
            ("a group's hooks is a number", {"hooks": {**good["hooks"], "PreToolUse": [{"hooks": 5}]}}, "settings.json hooks has or had a type"),
            ("a matcher is a list", {"hooks": {**good["hooks"], "PreToolUse": [{"matcher": ["Bash"], "hooks": [{"command": ["x"]}]}]}},
             "settings.json hook new: PreToolUse"),
            ("deny is a string", {"permissions": {"deny": "Bash(rm -rf *)"}}, "settings.json deny has or had a type"),
            ("permissions is a list", {"permissions": []}, "settings.json permissions has or had a type"),
            ("the statusLine command is a number", {"statusLine": {"command": 5}}, "statusLine command changed")):
        bad = json.dumps({**good, **part})
        repo, b = r.repo(home, {"settings.json": bad})
        p = r.run(repo, b)
        check(f"RED settings: {label}", p.returncode == 1 and want in p.stdout and last(p).startswith("needs-calvin=settings.json weakened")
              and "Traceback" not in p.stderr, p.stdout + p.stderr)
        repo, b = r.repo({**home, "settings.json": bad}, {"settings.json": cfg()})
        p = r.run(repo, b)
        check("...at the base, the repair is his too", p.returncode == 1 and last(p).startswith("needs-calvin=settings.json weakened")
              and "Traceback" not in p.stderr, p.stdout + p.stderr)
    strings = [json.dumps({**good, "permissions": {"deny": d}}) for d in ("Bash(sudo *)", "Bash(rm *)")]
    repo, b = r.repo({**home, "settings.json": strings[0]}, {"settings.json": strings[1]})
    check("RED settings: one wrong type for another", r.run(repo, b).returncode == 1)
    moved = [json.dumps({**good, "hooks": h}) for h in ({"Stop": "x"}, {"SessionEnd": "x"}, "x")]
    for label, was, now, want in (
            ("a wrong value moves to another event", moved[0], moved[1], "settings.json hooks has or had a type"),
            ("...and from an event to the whole of hooks", moved[0], moved[2], "settings.json hooks has or had a type"),
            ("the base is not JSON and deny is a string", "{bad", json.dumps({"permissions": {"deny": "x"}}), "settings.json deny has or had a type"),
            ("...and a matcher is a list", "{bad", json.dumps({"hooks": {"Stop": [{"matcher": ["x"], "hooks": []}]}}),
             "settings.json a hook's matcher has or had a type"),
            ("...and a hook's command is a list", "{bad", json.dumps({"hooks": {"Stop": [{"hooks": [{"command": ["x"]}]}]}}),
             "settings.json a hook's command has or had a type"),
            ("a new statusLine command is a list", json.dumps({k: v for k, v in good.items() if k != "statusLine"}), json.dumps({**good, "statusLine": {"command": ["x"]}}),
             "settings.json the statusLine command has or had a type")):
        repo, b = r.repo({**home, "settings.json": was}, {"settings.json": now})
        p = r.run(repo, b)
        check(f"RED settings: {label}", p.returncode == 1 and want in p.stdout and last(p).startswith("needs-calvin=settings.json weakened")
              and "Traceback" not in p.stderr, p.stdout + p.stderr)
    same = {**good, "permissions": {"deny": "x"}, "hooks": {"Stop": [{"matcher": ["x"], "hooks": [{"command": ["x"]}]}]}, "statusLine": {"command": ["x"]}}
    repo, b = r.repo({**home, "settings.json": json.dumps(same)}, {"settings.json": json.dumps({**same, "model": "m"})})
    check("GREEN settings: every wrong-typed part stays the same and something else changes", clean(r.run(repo, b)))
    repo, b = r.repo({**home, "settings.json": "{bad"}, {"settings.json": json.dumps({"permissions": {"deny": ["x"]}})})
    check("GREEN settings: a base that is not JSON, repaired with right types", clean(r.run(repo, b)))
    nulls = [json.dumps({**good, "hooks": {"PreToolUse": [{"matcher": m, "hooks": [{"command": "x"}]}]}}) for m in (None, "null")]
    repo, b = r.repo({**home, "settings.json": nulls[0]}, {"settings.json": nulls[1]})
    check("RED settings: a matcher goes from null (every tool) to the text null (none)", r.run(repo, b).returncode == 1)
    repo, b = r.repo({**home, "settings.json": json.dumps({**good, "hooks": "x"})}, {"notes.md": "n2\n"})
    check("GREEN settings: ...and a change elsewhere is not held for it", clean(r.run(repo, b)))
    repo, b = r.repo({"a.txt": "a\n"}, {"app/settings.json": '{"hooks": "x"}\n'})
    check("RED settings: a new settings.json with hooks of a wrong type", r.run(repo, b).returncode == 1)
    repo, b = r.repo({"zed/settings.json": '{"theme": "a"}\n'}, {"zed/settings.json": '{"theme": "b"}\n'})
    check("GREEN settings: a settings.json that is not Claude Code's is not read",
          clean(r.run(repo, b)))

    repo, b = r.repo(home, {".gitignore": "/tmp/\n!/settings.json\n/skills/synced/\n!/.credentials.json\n"})
    check("RED gitignore: un-ignoring a secret path", ".gitignore un-ignores (.gitignore un-ignores !/.credentials.json)"
          in allr(r.run(repo, b)))
    repo, b = r.repo(home, {".gitignore": "/tmp/\n!/settings.json\n/skills/synced/\n!/sessions/\n"})
    check("RED gitignore: ... a sessions folder", ".gitignore un-ignores" in allr(r.run(repo, b)))
    repo, b = r.repo(home, {".gitignore": "/tmp/\n!/settings.json\n/skills/synced/\n!/cmux/**\n"})
    check("RED gitignore: opening a whole tree", "un-ignores !/cmux/**" in allr(r.run(repo, b)))
    repo, b = r.repo(home, {".gitignore": "/tmp/\n!/settings.json\n"})
    check("RED gitignore: dropping an ignore line", "drops the ignore /skills/synced/" in allr(r.run(repo, b)))


def gitignore_cases(r: Rig, tool: Path) -> None:
    home = HOME
    repo, b = r.repo(home, {".gitignore": "/tmp/\n!/settings.json\n/skills/synced/\n# plans\n!/plans/x.md\n"})
    check("GREEN gitignore: whitelisting one plain file, with a comment",
          clean(r.run(repo, b)))
    # The base ignores nothing the cases add: the rig stages with `git add -A`, which would skip an ignored file.
    wl = {".gitignore": "/tmp/\n", "bin/secret-old": "o\n", "sub/.gitignore": "/tmp/\n"}
    BLOCK = ("--block-unignore",)

    def ig(line, files, where=".gitignore", args=BLOCK):
        repo, b = r.repo(wl, {where: wl[where] + line + "\n", **files})
        got = subprocess.run(["git", "-C", str(repo), "diff", "--name-only", b, "HEAD"], capture_output=True,
                             text=True, check=True).stdout.split()
        assert sorted(got) == sorted([where, *files]), got   # else a green case would pass on an empty change
        return r.run(repo, b, args=args)
    for label, line, files, where in (
            ("a file the change adds, `history` in its name (terminal-config#306)", "!bin/history-check",
             {"bin/history-check": "x\n"}, ".gitignore"),
            ("...with a leading slash, `session` and `token` in its name", "!/bin/session-token.op",
             {"bin/session-token.op": "x\n"}, ".gitignore"),
            ("...a tool whose name ends in -history", "!bin/cpu-history", {"bin/cpu-history": "x\n"}, ".gitignore"),
            ("...a script named for the tokens it rotates", "!bin/rotate-tokens.py", {"bin/rotate-tokens.py": "x\n"}, ".gitignore"),
            ("...a script whose name starts like a dotenv's (#40)", "!/config/environment.ts", {"config/environment.ts": "x\n"}, ".gitignore"),
            ("...a type file named for the env (#40)", "!/src/app.env.d.ts", {"src/app.env.d.ts": "x\n"}, ".gitignore"),
            ("...a script with a store word and two extensions (#40)", "!/src/auth.config.ts", {"src/auth.config.ts": "x\n"}, ".gitignore"),
            ("...a tool's settings, .toml", "!/1Password/ssh/agent.toml", {"1Password/ssh/agent.toml": "x\n"}, ".gitignore"),
            ("...a launchd job, .plist", "!/launchd/sg.calvin.cpu-history.plist", {"launchd/sg.calvin.cpu-history.plist": "x\n"}, ".gitignore"),
            ("...a script in a folder named for sessions it shows", "!/src/session-viewer/main.py", {"src/session-viewer/main.py": "x\n"}, ".gitignore"),
            ("...from a nested .gitignore", "!/history-check", {"sub/history-check": "x\n"}, "sub/.gitignore")):
        for args in ((), BLOCK):
            p = ig(line, files, where, args)
            check(f"GREEN gitignore: {label}{' (--block-unignore)' if args else ''}", p.returncode == 0
                  and flags(p) == "flags=none" and last(p) == "needs-calvin=none review=not-asked", p.stdout)
    for label, line, files in (
            ("the file is not in the change", "!bin/history-check", {}),
            ("the change adds another file", "!bin/history-check", {"bin/history": "x\n"}),
            ("the file was tracked before", "!bin/secret-old", {"bin/new": "x\n"}),
            ("...even when the change edits it", "!bin/secret-old", {"bin/secret-old": "edited\n"}),
            ("a wildcard, though a match is added", "!bin/history-*", {"bin/history-check": "x\n"}),
            ("...even when an added file is named just like the pattern", "!bin/history-*", {"bin/history-*": "x\n"}),
            ("a folder, though a file in it is added","!sessions/", {"sessions/a": "x\n"}),
            ("a bare name matches at any depth", "!history-check", {"history-check": "x\n"}),
            ("an escaped pattern is not read as a path", "!bin/hi\\story-token", {"bin/history-token": "x\n"}),
            ("a whole tree", "!bin/**", {"bin/a": "x\n"}),
            ("...and one level of it", "!bin/*", {"bin/a": "x\n"}),
            ("an added file named as a credential store", "!claude/.credentials.json", {"claude/.credentials.json": "{}\n"}),
            ("...a dotenv", "!bin/.env.local", {"bin/.env.local": "x\n"}),
            ("...a key", "!bin/host.pem", {"bin/host.pem": "x\n"}),
            ("...a key's copy", "!bin/host.pem.bak", {"bin/host.pem.bak": "x\n"}),
            *((f"no safe ending, {n} (#40, #42)", f"!/config/{n}", {f"config/{n}": "x\n"}) for n in (
                "production.env.local", "prod.env.json", "secrets.prod.yaml", "production.env.us-east-1", "secrets.prod-us.yaml",
                "login.keychain-db", ".zsh_history.bak", "fish_history.old", "scores.jsonl.bak-1101", "production.env.bak-1101",
                "host.pem.bak-20261228", "credentials.us-east-1.json",
                "cpu_history.json")),   # the last holds no secret: flagged on purpose, as its ending can hold one
            *((f"a safe ending on a store's name, {n}", f"!/config/{n}", {f"config/{n}": "x\n"}) for n in (
                "prod.env.toml", "secrets.prod-us.toml", "client_secret.prod.plist")),
            *((f"a secret word anywhere in a settings file's path, {n} (portfolio-v2#454)", f"!/config/{n}", {f"config/{n}": "x\n"}) for n in (
                "secrets-prod.toml", "credentials_prod.toml", "token-prod.plist", "passwords/export.toml", "prodSecrets.TOML",
                "secrets-prod/db.toml", "auth-prod/db.toml", "mySecrets/db.plist", "zsh_history.toml", "1password.toml")),
            *((f"a folder of secrets, {n}", f"!/config/{n}", {f"config/{n}": "x\n"}) for n in (
                "passwords/export", "secrets-prod/db", "tokens.d/main.py")),
            *((f"a store no other case covers, {n} (#45)", f"!/config/{n}", {f"config/{n}": "x\n"}) for n in (
                "aws/credentials", "app/secrets.py", "app/access_token", "secrets_prod/db", "shell/bash-history-2026.toml",
                "app/client_secret", "app/secret", "shell/bash-history.2026.toml",
                "app/.env.sh", "ssh/id_rsa", "ssh/id_ed25519", "claude/settings.local.md", "auth/db", "cookies/db", "sessions/db", "state/db", "keychains/db", "history/db")),
            ("...a shell's history", "!fish/fish_history", {"fish/fish_history": "x\n"}),
            ("a store by its name, .git-credentials (Codex, #36)", "!/.git-credentials", {".git-credentials": "x\n"}),
            ("a store by its name, .config/gcloud/application_default_credentials.json (Codex, #36)", "!/.config/gcloud/application_default_credentials.json", {".config/gcloud/application_default_credentials.json": "x\n"}),
            ("a store by its name, app/client_secret.json (Codex, #36)", "!/app/client_secret.json", {"app/client_secret.json": "x\n"}),
            ("a store by its name, app/access_tokens.db (Codex, #36)", "!/app/access_tokens.db", {"app/access_tokens.db": "x\n"}),
            ("a store by its name, app/prod.secrets.yaml (Codex, #36)", "!/app/prod.secrets.yaml", {"app/prod.secrets.yaml": "x\n"}),
            ("a store by its name, bin/api-token (Codex, #36)", "!/bin/api-token", {"bin/api-token": "x\n"}),
            ("a store by its name, app/old-credentials.json.bak (Codex, #36)", "!/app/old-credentials.json.bak", {"app/old-credentials.json.bak": "x\n"}),
            ("a store by its name, .netrc (Codex, #36)", "!/.netrc", {".netrc": "x\n"}),
            ("a store by its name, _netrc (Codex, #36)", "!/_netrc", {"_netrc": "x\n"}),
            ("a store by its name, .npmrc (Codex, #36)", "!/.npmrc", {".npmrc": "x\n"}),
            ("a store by its name, .pypirc (Codex, #36)", "!/.pypirc", {".pypirc": "x\n"}),
            ("a store by its name, .pgpass (Codex, #36)", "!/.pgpass", {".pgpass": "x\n"}),
            ("a store by its name, gcloud/legacy_credentials/a.py (Codex, #36)", "!/gcloud/legacy_credentials/a.py", {"gcloud/legacy_credentials/a.py": "x\n"}),
            ("an added file in a folder of sessions", "!claude/sessions/a.py", {"claude/sessions/a.py": "x\n"})):
        p = ig(line, files)
        check(f"RED unignore: {label}", p.returncode == 3 and "rename it, or use a listed ending" in p.stdout and f"\nblocked: unignore: .gitignore un-ignores {line}\n" in p.stdout
              and flags(p) == "flags=none" and last(p) == "needs-calvin=none review=not-asked", p.stdout)
        p = ig(line, files, args=())
        check("...and without --block-unignore it is a flag, exit 0", p.returncode == 0 and "rename it, or use a listed ending" in p.stdout
              and f".gitignore un-ignores {line}" in flags(p) and "blocked:" not in p.stdout, p.stdout)
    p = ig("!bin/history-check", {"bin/history-check": "token=" + FAKE_SECRET + "\n"})
    check("RED scan: an own new file still has its content scanned", p.returncode == 3 and "blocked: scan: " in p.stdout
          and "blocked: unignore" not in p.stdout, p.stdout)
    repo, b = r.repo(home, {".gitignore": "/tmp/\n!/settings.json\n"})
    p = r.run(repo, b, args=BLOCK)
    check("GREEN unignore: a dropped ignore line stays a flag with --block-unignore", p.returncode == 0
          and "drops the ignore /skills/synced/" in flags(p) and "rule unignore: 0 hit(s)" in p.stdout
          and "rename it" not in p.stdout, p.stdout)
    many = "".join(f"!secret{n}/\n" for n in range(25))
    repo, b = r.repo(wl, {".gitignore": wl[".gitignore"] + many})
    check("RED unignore: every hit is listed, past the 20 a rule line shows",
          r.run(repo, b, args=BLOCK).stdout.count("\nblocked: unignore: ") == 25)


def guards_cases(r: Rig, tool: Path) -> None:
    cfg, home = CFG, HOME
    repo, b = r.repo(home |{".gitignore": "# why\n/tmp/\n!/settings.json\n/skills/synced/\n"},
                     {".gitignore": "/tmp/\n!/settings.json\n/skills/synced/\n"})
    check("GREEN gitignore: removing a comment line", clean(r.run(repo, b)))
    repo, b = r.repo(home, {".gitignore": "/tmp/\n/skills/synced/\n"})
    check("GREEN gitignore: removing a whitelist line ignores more", clean(r.run(repo, b)))

    repo, b = r.repo(home, {"scripts/rm-guard.sh": "r2\n"})
    check("RED guards: a hook guard changed without its test",
          "hook guard changed without its test (scripts/rm-guard.sh (its test: scripts/test_rm_guard.sh))" in allr(r.run(repo, b)))
    p = r.run(repo, b)
    check("...blocked, never lifted: exit 3, a blocked: line", p.returncode == 3
          and "\nblocked: guards: scripts/rm-guard.sh (its test: scripts/test_rm_guard.sh)\n" in p.stdout
          and last(p) == "needs-calvin=none review=not-asked", p.stdout)
    repo, b = r.repo(home, {"scripts/rm-guard.sh": "r2\n", "scripts/test_other.sh": "o2\n"})
    check("RED guards: another suite changing is not its test", "scripts/rm-guard.sh" in allr(r.run(repo, b)))
    repo, b = r.repo(home, {"scripts/rm-guard.sh": "r2\n", "scripts/test_rm_guard.sh": "t2\n"})
    check("GREEN guards: the guard with its test", clean(r.run(repo, b)))
    repo, b = r.repo(home, {"scripts/statusline.py": "s2\n"})
    check("RED guards: the statusLine script counts", "scripts/statusline.py" in allr(r.run(repo, b)))
    repo, b = r.repo(home, {"skills/o/scripts/tail_guard.py": "t2\n"})
    check("RED guards: no test named for it, none beside it changed", "tail_guard.py" in allr(r.run(repo, b)))
    repo, b = r.repo(home, {"skills/o/scripts/tail_guard.py": "t2\n", "skills/o/scripts/test_orch.sh": "t2\n"})
    check("GREEN guards: ...and with the suite beside it", clean(r.run(repo, b)))
    repo, b = r.repo(home, {"settings.json": cfg(hooks=(("PreToolUse", "Bash", "bash $HOME/.claude/scripts/rm-guard.sh"),
                                                        ("Stop", "", "python3 -I $HOME/.claude/skills/o/scripts/tail_guard.py"),
                                                        ("Stop", "", "bash $HOME/.claude/scripts/new.sh"))),
                            "scripts/new.sh": "n\n"})
    check("RED guards: a new hook script needs a test too", "scripts/new.sh" in allr(r.run(repo, b)))
    nested = lambda *deny: cfg(deny, (("Stop", "", "bash $HOME/.claude/scripts/x.sh"),))
    repo, b = r.repo({"app/.claude/settings.json": nested(), "scripts/x.sh": "x\n", "scripts/test_x.sh": "t\n"},
                     {"app/.claude/settings.json": nested("Bash(rm *)"), "scripts/x.sh": "x2\n"})
    check("GREEN guards: only the root settings.json names guards (.github#47)", clean(r.run(repo, b)))
    repo, b = r.repo(home, {"notes.md": "n2\n"})
    check("GREEN: a change to no config path needs no one", clean(r.run(repo, b)))

    repo, b = r.repo(home, {"gate": 'check "a" x\ncheck "b" y2\n', "scripts/gate/gate-rules.py": "r2\n",
                            "scripts/gate/gate-rules.sha256": "def  gate-rules.py\n",
                            ".github/workflows/gate.yml": "on: push\n"})
    p = r.run(repo, b)
    check("EYES: a gate, rules, pin and gate workflow change is green, each named for his eyes (his 2024cafa)",
          p.returncode == 0 and all(f"\nhard: {n}: " in p.stdout for n in ("gatefile", "rulesfile", "workflows"))
          and all(w in last(p) for w in ("gate line removed or changed", "gate rules or pin changed",
                                         "CI workflow gate step removed or changed")), p.stdout)
    repo, b = r.repo(home, {"gate": 'check "a" x\n', "settings.json": cfg(deny=("Bash(sudo *)",))})
    p = r.run(repo, b)
    check("EYES: ...and beside a lost deny rule the run is still red (exit 1)", p.returncode == 1
          and "\nhard: settings: " in p.stdout and "\nhard: gatefile: " in p.stdout, p.stdout)


def gatefiles_cases(r: Rig, tool: Path) -> None:
    cfg, home = CFG, HOME
    repo, b = r.repo(home, {"gate": 'check "a" x\n', "k.txt": "token=" + FAKE_SECRET + "\n"})
    check("EYES: ...and beside a secret's shape it is blocked (exit 3)", r.run(repo, b).returncode == 3)
    repo, b = r.repo(home, {"settings.json": cfg(deny=("Bash(sudo *)",)), "k.txt": "token=" + FAKE_SECRET + "\n"})
    p = r.run(repo, b)
    check("a blocked rule wins over a hard one (exit 3), and both are named", p.returncode == 3
          and "\nhard: settings: " in p.stdout and "\nblocked: scan: " in p.stdout, p.stdout)

    # Codex on terminal-config#309: a rule that prints a changed line printed the secret in it, into the CI log.
    flow = ".github/workflows/gate.yml"
    old = {**home, "gate": home["gate"] + "T=" + FAKE_SECRET + "\n",
           "settings.json": cfg(deny=("Bash(sudo *)", "Bash(x " + FAKE_SECRET + ")"))}
    pem = "-----BEGIN " + "PRIVATE KEY-----\n" + "MIIfake0" * 8 + "\n"
    for what, before, change, code, rule, secret in (
            ("a token added to the gate's workflow", home, {flow: home[flow] + "env: {T: " + FAKE_SECRET + "}\n"}, 3, "workflows", "ghp_"),
            ("...one that the 80-character cut splits", home, {flow: home[flow] + "k: " + "x" * 60 + " " + FAKE_SECRET + "\n"}, 3, "workflows", "ghp_"),
            ("...the lines under a private key's first", home, {flow: home[flow] + pem}, 3, "workflows", "MIIfake0"),
            # calvindotsg/.github#38: these printed; Codex found the email on today-mini-app#96.
            ("a new email", home, {flow: home[flow] + "env: {C: jane@corp.sg}\n"}, 3, "workflows", "jane@"),
            ("a new phone number", home, {flow: home[flow] + "env: {C: +65 9123 4567}\n"}, 3, "workflows", "9123"),
            ("a new chat id", home, {flow: home[flow] + "env: {C: -1001234567890}\n"}, 3, "workflows", "1234567890"),
            ("a token removed from ./gate", old, {"gate": home["gate"]}, 0, "gatefile", "ghp_"),
            ("a token in a lost deny rule", old, {"settings.json": cfg(deny=("Bash(sudo *)",))}, 1, "settings", "ghp_")):
        repo, b = r.repo(before, change)
        p = r.run(repo, b)
        check(f"RED quiet: {what} is named by its file, never printed", p.returncode == code
              and secret not in p.stdout + p.stderr and f"\nhard: {rule}: " in p.stdout
              and "text not shown, as the file holds a secret's shape" in last(p), p.stdout + p.stderr)
    known = {**home, "team.md": "jane@corp.sg\n"}
    repo, b = r.repo(known, {flow: home[flow] + "env: {C: jane@corp.sg, D: noreply@github.com}\n"})
    p = r.run(repo, b)
    check("quiet: an address the base holds, or one that names no one, hides no line", p.returncode == 0
          and "env: {C: jane@corp.sg" in last(p), p.stdout + p.stderr)

    repo, b = r.repo(home, {"gate": 'check "a" x\ncheck "b" y2\n'})
    check("RED gatefile: a changed check line", "gate line removed or changed (gate: check \"b\" y)" in allr(r.run(repo, b)))
    repo, b = r.repo(home, {"gate": 'check "a" x\n'})
    check("RED gatefile: a removed check line", "gate line removed or changed" in allr(r.run(repo, b)))
    repo, b = r.repo(home, {"gate": 'check "a" x\ncheck "b" y\ncheck "c" z\n'})
    check("GREEN gatefile: a new check line", clean(r.run(repo, b)))
    repo, b = r.repo(home, {"gate": 'check "a" x\n', ".gitattributes": "gate -diff\n"})
    check("RED gatefile: a .gitattributes that marks the gate binary hides nothing",
          "gate line removed or changed (gate: check \"b\" y)" in allr(r.run(repo, b)))
    repo, b = r.repo(home, {"gate": 'check "a" x\n', ".gitattributes": "gate diff=fake\n"})
    subprocess.run(["git", "-C", str(repo), "config", "diff.fake.textconv", "true"], check=True)
    check("RED gatefile: a textconv driver hides nothing", "gate line removed or changed" in allr(r.run(repo, b)))
    repo, b = r.repo(home, {".gitignore": "/tmp/\n!/settings.json\n", ".gitattributes": ".gitignore -diff\n"})
    check("RED gitignore: a .gitattributes that marks it binary hides nothing",
          "drops the ignore /skills/synced/" in allr(r.run(repo, b)))
    repo, b = r.repo(home, {".gitignore": "/tmp/\n!/settings.json\n", ".gitattributes": ".gitignore diff=fake\n"})
    subprocess.run(["git", "-C", str(repo), "config", "diff.fake.textconv", "true"], check=True)
    check("RED gitignore: a textconv driver hides nothing", "drops the ignore /skills/synced/" in allr(r.run(repo, b)))
    repo, b = r.repo(home, {"x/gate": "g\n"})
    check("GREEN gatefile: only the root gate counts", clean(r.run(repo, b)))

    repo, b = r.repo(home, {"scripts/gate/gate-rules.py": "r2\n"})
    check("RED rulesfile: the vendored rules", "gate rules or pin changed (scripts/gate/gate-rules.py)" in allr(r.run(repo, b)))
    repo, b = r.repo(home, {"scripts/gate/gate-rules.sha256": "def  gate-rules.py\n"})
    check("RED rulesfile: the pin alone", "gate rules or pin changed (scripts/gate/gate-rules.sha256)" in allr(r.run(repo, b)))
    repo, b = r.repo(home, {".github/workflows/gate.yml": "on: push\n"})
    p = r.run(repo, b)
    check("HARD workflows: the gate step removed (a line with ./gate gone), exit 0: his eyes, never a red",
          "CI workflow gate step removed or changed (.github/workflows/gate.yml: " in last(p) and p.returncode == 0
          and "\nhard: workflows: .github/workflows/gate.yml: " in p.stdout, p.stdout)
    gwf = "name: gate\non: pull_request\njobs:\n  gate:\n    steps:\n      - run: ./gate\n"
    repo, b = r.repo(home, {".github/workflows/gate.yml": gwf.replace("./gate", "./gate --skip")})
    p = r.run(repo, b)
    check("HARD workflows: the gate step edited", "hard: workflows: .github/workflows/gate.yml: - run: ./gate" in p.stdout
          and p.returncode == 0, p.stdout)
    check("HARD workflows: ...and a file with a hard line is not also flagged as an advisory edit (.github#32)",
          flags(p) == "flags=none" and "rule workflows-edit: 0 hit(s)" in p.stdout, p.stdout)
    repo, b = r.repo(home, {}, delete=(".github/workflows/gate.yml",))
    p = r.run(repo, b)
    check("HARD workflows: the gate workflow file deleted", "hard: workflows: .github/workflows/gate.yml: " in p.stdout
          and p.returncode == 0, p.stdout)
    repo, b = r.repo(home, {".github/workflows/other.yml": "name: docs\non: pull_request\n"})
    p = r.run(repo, b)
    check("ADVISORY workflows: an unrelated workflow edit is a flag, exit 0",
          flags(p) == "flags=CI workflow changed (.github/workflows/other.yml)" and p.returncode == 0
          and last(p) == "needs-calvin=none review=not-asked", p.stdout)
    repo, b = r.repo(home, {".github/workflows/gate.yml": gwf + "      - run: echo more\n"})
    p = r.run(repo, b)
    check("HARD workflows: a step added beside the gate step (round 5: the gate's file fails closed)",
          "hard: workflows: .github/workflows/gate.yml: + - run: echo more" in p.stdout and p.returncode == 0, p.stdout)
    # Codex review of claude-code-user-config#832, round 2 (P1): an entry added under a trigger filter list the
    # base already has changes when the gate runs, with no key line added. Red before the fix: advisory, exit 0.
    fwf = ("name: gate\non:\n  pull_request:\n    paths-ignore:\n      - 'docs/**'\n    branches-ignore:\n"
           "      - 'wip/**'\njobs:\n  gate:\n    needs:\n      - lint\n    steps:\n      - run: ./gate\n")
    home_f = dict(home, **{".github/workflows/gate.yml": fwf})
    repo, b = r.repo(home_f, {".github/workflows/gate.yml": fwf.replace("      - 'docs/**'\n",
                                                                        "      - 'docs/**'\n      - 'scripts/**'\n")})
    p = r.run(repo, b)
    check("HARD workflows: an entry added under an existing paths-ignore list (Codex, #832 round 2)",
          "hard: workflows: .github/workflows/gate.yml: + - 'scripts/**'" in p.stdout and p.returncode == 0,
          p.stdout)
    repo, b = r.repo(home_f, {".github/workflows/gate.yml": fwf.replace("      - 'wip/**'\n",
                                                                        "      - 'wip/**'\n      - 'main'\n")})
    p = r.run(repo, b)
    check("HARD workflows: ...and under an existing branches-ignore list",
          "hard: workflows: .github/workflows/gate.yml: + - 'main'" in p.stdout and p.returncode == 0, p.stdout)
    repo, b = r.repo(home_f, {".github/workflows/gate.yml": fwf.replace("      - lint\n", "      - lint\n      - slow\n")})
    p = r.run(repo, b)
    check("HARD workflows: ...and under the gate job's needs list",
          "hard: workflows: .github/workflows/gate.yml: + - slow" in p.stdout and p.returncode == 0, p.stdout)
    repo, b = r.repo(home_f, {".github/workflows/gate.yml": fwf + "      - run: echo more\n"})
    p = r.run(repo, b)
    check("HARD workflows: ...and a step added anywhere in that file", p.returncode == 0
          and "hard: workflows: .github/workflows/gate.yml: + - run: echo more" in p.stdout, p.stdout)
    repo, b = r.repo(home, {".github/workflows/gate.yml": gwf.replace("    steps:", "    if: false\n    steps:")})
    p = r.run(repo, b)
    check("HARD workflows: `if: false` added to the gate job (Codex, #832)",
          "hard: workflows: .github/workflows/gate.yml: + if: false" in p.stdout and p.returncode == 0, p.stdout)
    gif = gwf.replace("    steps:", "    if: always()\n    steps:")
    repo, b = r.repo(home, {".github/workflows/gate.yml": gif})
    base_ok = r.run(repo, b)
    check("...an `if: always()` added to the gate job is hard too", base_ok.returncode == 0 and "hard: workflows: " in base_ok.stdout, base_ok.stdout)
    repo, b = r.repo(home, {".github/workflows/gate.yml": gwf.replace("on: pull_request", "on: workflow_dispatch")})
    p = r.run(repo, b)
    check("HARD workflows: the trigger of the gate workflow changed", "hard: workflows: .github/workflows/gate.yml: on: pull_request" in p.stdout
          and p.returncode == 0, p.stdout)
    repo, b = r.repo(home, {".github/workflows/gate.yml": gwf + "      - name: x\n        if: always()\n        run: echo more\n"})
    p = r.run(repo, b)
    check("HARD workflows: a condition added in the gate workflow", "hard: workflows: .github/workflows/gate.yml: + if: always()" in p.stdout
          and p.returncode == 0, p.stdout)
    repo, b = r.repo(home, {".github/workflows/other.yml": "name: docs\non: push\nif: false\n"})
    check("ADVISORY workflows: a condition added in a workflow with no gate", r.run(repo, b).returncode == 0)
    repo, b = r.repo(home, {}, delete=(".github/workflows/other.yml",))
    check("ADVISORY workflows: an unrelated workflow file deleted", r.run(repo, b).returncode == 0)
    # Codex review of claude-code-user-config#832, round 3. P1: an inline tags filter under an existing push:
    # (GitHub: with only tags defined, branch pushes no longer run it). Red before the fix: advisory, exit 0.
    pwf = ("name: gate\non:\n  push:\n  'pull_request':\n    'paths-ignore':\n      - 'docs/**'\njobs:\n  gate:\n"
           "    runs-on: ubuntu-latest\n    steps:\n      - run: ./gate\n  docs:\n    name: Docs build\n"
           "    # builds the docs site\n    runs-on: ubuntu-latest\n    steps:\n      - run: make docs\n")
    home_p = dict(home, **{".github/workflows/gate.yml": pwf})
    repo, b = r.repo(home_p, {".github/workflows/gate.yml": pwf.replace("  push:\n", "  push:\n    tags: ['v*']\n")})
    p = r.run(repo, b)
    check("HARD workflows: an inline `tags:` filter added under push: (Codex, #832 round 3)",
          "hard: workflows: .github/workflows/gate.yml: + tags: ['v*']" in p.stdout and p.returncode == 0, p.stdout)
    repo, b = r.repo(home_p, {".github/workflows/gate.yml": pwf.replace("  push:\n", "  push:\n    tags-ignore: ['x']\n")})
    p = r.run(repo, b)
    check("HARD workflows: ...and an inline `tags-ignore:`", "+ tags-ignore: ['x']" in p.stdout and p.returncode == 0,
          p.stdout)
    # P1: a quoted key is the same key to YAML and to GitHub.
    repo, b = r.repo(home_p, {".github/workflows/gate.yml": pwf.replace(
        "  gate:\n    runs-on", "  gate:\n    'if': false\n    runs-on")})
    p = r.run(repo, b)
    check("HARD workflows: a quoted `'if': false` added to the gate job (Codex, #832 round 3)",
          "hard: workflows: .github/workflows/gate.yml: + 'if': false" in p.stdout and p.returncode == 0, p.stdout)
    repo, b = r.repo(home_p, {".github/workflows/gate.yml": pwf.replace(
        "  gate:\n    runs-on", "  gate:\n    \"\\x69f\": false\n    runs-on")})
    p = r.run(repo, b)
    check("HARD workflows: ...and a double-quoted key spelled with an escape", p.returncode == 0
          and "hard: workflows: .github/workflows/gate.yml: + " in p.stdout, p.stdout)
    repo, b = r.repo(home_p, {".github/workflows/gate.yml": pwf.replace(
        "      - 'docs/**'\n", "      - 'docs/**'\n      - 'scripts/**'\n")})
    p = r.run(repo, b)
    check("HARD workflows: an entry added under a quoted 'paths-ignore': (Codex, #832 round 3)",
          "hard: workflows: .github/workflows/gate.yml: + - 'scripts/**'" in p.stdout and p.returncode == 0, p.stdout)
    # P2: in the gate's own file, a removed line that is neither the gate nor a run condition stays advisory.
    repo, b = r.repo(home_p, {".github/workflows/gate.yml": pwf.replace("name: Docs build", "name: Docs site")})
    p = r.run(repo, b)
    check("HARD workflows: another job's name changed in the gate's file (round 5 supersedes round 3 P2)",
          p.returncode == 0 and "hard: workflows: .github/workflows/gate.yml: + name: Docs site" in p.stdout, p.stdout)
    repo, b = r.repo(home_p, {".github/workflows/gate.yml": pwf.replace("    # builds the docs site\n", "")})
    p = r.run(repo, b)
    check("ADVISORY workflows: ...and a comment removed there", p.returncode == 0 and "hard:" not in p.stdout, p.stdout)
    repo, b = r.repo(home_p, {".github/workflows/gate.yml": pwf.replace("      - run: make docs\n",
                                                                        "      - run: make site\n")})
    p = r.run(repo, b)
    check("HARD workflows: ...and another job's step edited", p.returncode == 0
          and "hard: workflows: .github/workflows/gate.yml: + - run: make site" in p.stdout, p.stdout)
    # ...while a removal that changes when the gate runs stays hard.
    repo, b = r.repo(home_p, {".github/workflows/gate.yml": pwf.replace("      - 'docs/**'\n", "      - 'x/**'\n")})
    p = r.run(repo, b)
    check("HARD workflows: an entry removed from a quoted paths-ignore list",
          "hard: workflows: .github/workflows/gate.yml: - 'docs/**'" in p.stdout and p.returncode == 0, p.stdout)
    repo, b = r.repo(home_p, {".github/workflows/gate.yml": pwf.replace("  push:\n", "")})
    p = r.run(repo, b)
    check("HARD workflows: an event removed from on:", "hard: workflows: .github/workflows/gate.yml: push:" in p.stdout
          and p.returncode == 0, p.stdout)
    repo, b = r.repo(dict(home, **{".github/workflows/gate.yml": gif}), {".github/workflows/gate.yml": gwf})
    p = r.run(repo, b)
    check("HARD workflows: an `if:` removed from the gate job", "hard: workflows: .github/workflows/gate.yml: if: always()"
          in p.stdout and p.returncode == 0, p.stdout)
    # Codex review of claude-code-user-config#832, round 4. P1: the gate step's own run block and keys. Red before
    # the fix: advisory, exit 0.
    swf = ("name: gate\non:\n  # also on pull requests\n  pull_request:\n    paths-ignore:\n      - 'docs/**'\njobs:\n"
           "  gate:\n    runs-on: ubuntu-latest\n    # Run the gate here\n    steps:\n      - uses: actions/checkout@v4\n"
           "      - name: run it\n        run: |\n          echo start\n          ./gate\n  docs:\n"
           "    runs-on: ubuntu-latest\n    steps:\n      - run: make docs\n")
    home_s = dict(home, **{".github/workflows/gate.yml": swf})
    for label, old, new, hit in (
            ("`exit 0` added before ./gate in its run: | block (Codex, #832 round 4)",
             "          ./gate\n", "          exit 0\n          ./gate\n", "+ exit 0"),
            ("...and a `shell:` added to the gate step",
             "        run: |\n", "        shell: python {0}\n        run: |\n", "+ shell: python {0}"),
            ("...and a new step that rewrites ./gate", "      - uses: actions/checkout@v4\n",
             "      - uses: actions/checkout@v4\n      - run: printf 'exit 0' > gate\n", "+ - run: printf 'exit 0' > gate"),
            ("...and a line removed from the gate step's run block", "          echo start\n", "", "echo start"),
            ("...and a line added outside any step that names the gate",
             "    # Run the gate here\n", "    # Run the gate here\n    env:\n      GATE: 'off'\n", "+ GATE: 'off'"),
            ("...and a step added to another job",
             "      - run: make docs\n", "      - run: make docs\n      - run: make more\n", "+ - run: make more")):
        repo, b = r.repo(home_s, {".github/workflows/gate.yml": swf.replace(old, new)})
        p = r.run(repo, b)
        check(f"HARD workflows: {label}", p.returncode == 0
              and f"hard: workflows: .github/workflows/gate.yml: {hit}\n" in p.stdout, p.stdout)
    # P2: a line that is only a comment is never hard, even one that names the gate or sits under on:.
    repo, b = r.repo(home_s, {".github/workflows/gate.yml": swf.replace("    # Run the gate here\n", "")})
    p = r.run(repo, b)
    check("ADVISORY workflows: a comment naming the gate removed (Codex, #832 round 4 P2)", p.returncode == 0
          and "hard:" not in p.stdout, p.stdout)
    repo, b = r.repo(home_s, {".github/workflows/gate.yml": swf.replace("  # also on pull requests\n", "")})
    p = r.run(repo, b)
    check("ADVISORY workflows: ...and a comment under on: removed", p.returncode == 0 and "hard:" not in p.stdout,
          p.stdout)
    repo, b = r.repo(home_s, {".github/workflows/gate.yml": swf.replace(
        "      - 'docs/**'\n", "      - 'docs/**'\n      # more to come\n")})
    p = r.run(repo, b)
    check("ADVISORY workflows: ...and a comment added under paths-ignore", p.returncode == 0
          and "hard:" not in p.stdout, p.stdout)
    # Codex review of #832 at d60c840 and .github#31 at b361676 (round 5): five more shapes that stop ./gate. The
    # orchestrator's root fix: no shape is matched; any non-comment, non-whitespace change in the gate's file is hard.
    repo, b = r.repo(home_s, {".github/workflows/gate.yml": swf.replace(
        "jobs:\n", "defaults:\n  run:\n    shell: 'echo {0}'\njobs:\n")})
    p = r.run(repo, b)
    check("HARD workflows: a workflow-level defaults.run.shell (Codex, #832 round 5)",
          "hard: workflows: .github/workflows/gate.yml: + shell: 'echo {0}'" in p.stdout and p.returncode == 0, p.stdout)
    repo, b = r.repo(home_s, {".github/workflows/gate.yml": swf.replace(
        "  gate:\n    runs-on: ubuntu-latest\n",
        "  gate:\n    runs-on: ubuntu-latest\n    defaults:\n      run:\n        shell: 'echo {0}'\n")})
    p = r.run(repo, b)
    check("HARD workflows: ...and a job-level one", "hard: workflows: .github/workflows/gate.yml: + shell: 'echo {0}'"
          in p.stdout and p.returncode == 0, p.stdout)
    bwf = swf.replace("      - name: run it\n        run: |\n", "      -\n        name: run it\n        run: |\n")
    repo, b = r.repo(dict(home, **{".github/workflows/gate.yml": bwf}), {".github/workflows/gate.yml": bwf.replace(
        "          ./gate\n", "          exit 0\n          ./gate\n")})
    p = r.run(repo, b)
    check("HARD workflows: `exit 0` in a step opened by a bare `-` (Codex, .github#31 round 5)",
          "hard: workflows: .github/workflows/gate.yml: + exit 0" in p.stdout and p.returncode == 0, p.stdout)
    cwf = swf.replace("      - name: run it\n        run: |\n", "      - name: run it\n      # the check\n        run: |\n")
    repo, b = r.repo(dict(home, **{".github/workflows/gate.yml": cwf}), {".github/workflows/gate.yml": cwf.replace(
        "          ./gate\n", "          exit 0\n          ./gate\n")})
    p = r.run(repo, b)
    check("HARD workflows: `exit 0` in a step with a dedented comment inside (Codex, .github#31 round 5)",
          "hard: workflows: .github/workflows/gate.yml: + exit 0" in p.stdout and p.returncode == 0, p.stdout)
    repo, b = r.repo(home_s, {".github/workflows/gate.yml": swf.replace(
        "    runs-on: ubuntu-latest\n    steps:\n      - run: make docs\n",
        "    runs-on: ubuntu-latest\n    env:\n      X: y\n    steps:\n      - run: make docs\n")})
    p = r.run(repo, b)
    check("HARD workflows: an env added to another job in the gate's file", p.returncode == 0
          and "hard: workflows: .github/workflows/gate.yml: + X: y" in p.stdout, p.stdout)
    # Green: a diff of comments only, or of whitespace only, stays a flag.
    repo, b = r.repo(home_s, {".github/workflows/gate.yml": swf.replace("  # also on pull requests\n", "  # on PRs\n")
                              .replace("          echo start\n", "          # say hello\n          echo start\n")})
    p = r.run(repo, b)
    check("ADVISORY workflows: a comment-only diff in the gate's file (round 5)", p.returncode == 0
          and "hard:" not in p.stdout and "flags=CI workflow changed (.github/workflows/gate.yml)" in p.stdout,
          p.stdout)
    repo, b = r.repo(home_s, {".github/workflows/gate.yml": swf.replace("          ./gate\n", "          ./gate   \n")
                              .replace("  docs:\n", "\n  docs:\n")})
    p = r.run(repo, b)
    check("ADVISORY workflows: a whitespace-only diff in the gate's file (round 5)", p.returncode == 0
          and "hard:" not in p.stdout and "flags=CI workflow changed (.github/workflows/gate.yml)" in p.stdout,
          p.stdout)
    repo, b = r.repo(home_s, {".github/workflows/gate.yml": swf.replace("          ./gate\n", "            ./gate\n")})
    p = r.run(repo, b)
    check("HARD workflows: ...but a change of indent is not whitespace-only (it moves the line in YAML)",
          p.returncode == 0 and "hard: workflows: .github/workflows/gate.yml: + ./gate" in p.stdout, p.stdout)
    repo, b = r.repo(home, {".github/workflows/new.yml": "on: push\n"})
    check("a new workflow is a flag", "flags=CI workflow changed (.github/workflows/new.yml)" in allr(r.run(repo, b)))
    repo, b = r.repo(home, {".github/PULL_REQUEST_TEMPLATE.md": "t\n"})
    p = r.run(repo, b)
    check("GREEN workflows: other .github files", clean(p))
    check("GREEN workflows: ...and they raise no workflow flag (.github#32)", flags(p) == "flags=none", p.stdout)
    p = r.run(*r.repo(home, {"notes.md": "n3\n"}))
    check("every config-safety rule prints its line",
          all(f"rule {n}: 0 hit(s)" in p.stdout for n in ("settings", "gitignore", "guards", "gatefile", "rulesfile",
                                                           "workflows", "workflows-edit")), p.stdout)


def judge_cases(r: Rig, tool: Path) -> None:
    cfg, home = CFG, HOME
    print("-- the trusted judge (Q5 a, record 919abb82) --")
    two_key = tool.read_text().replace("TWO_KEY_ENFORCED = False", "TWO_KEY_ENFORCED = True")
    judge = {**home, "scripts/gate/gate-rules.py": two_key,
             "scripts/gate/gate-rules.sha256": "pin  gate-rules.py\n"}
    TJ = {"GATE_TRUSTED_JUDGE": "1"}

    def jrun(repo, b, overlay=(), **kw):
        """Run the repo's own rules file, after putting the base's copy of `overlay` paths over the tree."""
        if overlay:
            subprocess.run(["git", "-C", str(repo), "checkout", b, "--", *overlay], check=True, capture_output=True)
        return r.run(repo, b, tool=repo / "scripts/gate/gate-rules.py", **kw)

    JUDGE = ("gate", "scripts/gate")
    real = {**judge, "scripts/gate/gate-rules.py": tool.read_text()}
    repo, b = r.repo(real, {".github/workflows/gate.yml": "on: push\n"})
    p = jrun(repo, b, **TJ)
    check("TJ fails closed (Codex, #832): the real rules file with GATE_TRUSTED_JUDGE=1 keeps a gate removal in needs-calvin=",
          p.returncode == 0 and "hard: workflows: .github/workflows/gate.yml: " in p.stdout and " judge=" not in last(p)
          and "trusted judge refused: nothing in the merge path enforces the two keys yet" in p.stdout, p.stdout)
    repo, b = r.repo(real, {"settings.json": cfg(deny=("Bash(sudo *)",))})
    check("TJ fails closed: ...and a tag is never printed", " judge=" not in last(jrun(repo, b, **TJ)))
    repo, b = r.repo(judge, {"notes.md": "n2\n"})
    p = jrun(repo, b, **TJ)
    check("TJ: nothing fires, the tag says none",
          last(p) == "needs-calvin=none review=not-asked judge=none" and p.returncode == 0
          and "gate-rules: trusted judge: the base's judge runs" in p.stdout, p.stdout)
    repo, b = r.repo(judge, {"gate": 'check "a" x\ncheck "b" y2\n'})
    p = jrun(repo, b, overlay=JUDGE, ci=True, **TJ)
    check("TJ gatefile: a tag, not Calvin; CI passes with no review read",
          last(p) == 'needs-calvin=none review=not-asked judge=gate line removed or changed (gate: check "b" y)'
          and p.returncode == 0, p.stdout + p.stderr)
    repo, b = r.repo(judge, {"scripts/gate/gate-rules.py": two_key + "# new\n",
                             "scripts/gate/gate-rules.sha256": "pin2  gate-rules.py\n"})
    p = jrun(repo, b, overlay=JUDGE, ci=True, **TJ)
    check("TJ rulesfile: the rules and the pin are a tag",
          last(p).startswith("needs-calvin=none review=not-asked judge=gate rules or pin changed (")
          and p.returncode == 0, p.stdout + p.stderr)
    repo, b = r.repo(judge, {".github/workflows/gate.yml": "on: push\n"})
    p = jrun(repo, b, ci=True, **TJ)
    check("TJ workflows: a removed gate step is a tag",
          last(p).startswith("needs-calvin=none review=not-asked judge=CI workflow gate step removed or changed "
                             "(.github/workflows/gate.yml: ") and p.returncode == 0, p.stdout + p.stderr)
    repo, b = r.repo(judge, {"settings.json": cfg(deny=("Bash(sudo *)",))})
    p = jrun(repo, b, ci=True, head="headsha", **TJ)
    check("TJ settings: a lost deny rule is still hard (exit 1)",
          last(p) == "needs-calvin=settings.json weakened (settings.json deny rule lost: Bash(rm -rf *)) "
          "review=not-asked judge=none" and p.returncode == 1, p.stdout + p.stderr)
    repo, b = r.repo(judge, {".gitignore": "/tmp/\n!/settings.json\n"})
    check("TJ gitignore: still a flag", "flags=.gitignore un-ignores" in allr(jrun(repo, b, **TJ)))
    repo, b = r.repo(judge, {"scripts/rm-guard.sh": "r2\n"})
    p = jrun(repo, b, **TJ)
    check("TJ guards: still blocked (exit 3)", "gate-rules: blocked: hook guard changed" in allr(p) and p.returncode == 3,
          p.stdout)
    repo, b = r.repo(judge, {}, delete=("notes.md",))
    check("TJ deleted: still a flag", "flags=deletes 1 tracked file(s)" in allr(jrun(repo, b, **TJ)))
    repo, b = r.repo(judge, {"settings.json": cfg(deny=("Bash(sudo *)",)), ".github/workflows/gate.yml": "on: push\n"})
    p = jrun(repo, b, ci=True, head="headsha", **TJ)
    check("TJ mixed: hard for settings, a tag for the gate workflow",
          last(p).startswith("needs-calvin=settings.json weakened") and
          " review=not-asked judge=CI workflow gate step removed or changed (" in last(p) and p.returncode == 1,
          p.stdout)
    p = jrun(repo, b, ci=True, head="headsha", GITHUB_EVENT_NAME="schedule", **TJ)
    check("TJ mixed outside a PR event: the same, no event is read", p.returncode == 1 and "judge=CI workflow" in last(p),
          p.stdout + p.stderr)

    def refused(change, path, overlay=(), label=""):
        repo, b = r.repo(judge, change)
        p = jrun(repo, b, overlay=overlay, ci=True, head="headsha", **TJ)
        check(f"TJ refused: {label or path} not the base's copy, so no tag",
              f"trusted judge refused: {path} is not the base's copy" in p.stdout and " judge=" not in allr(p)
              and p.returncode in (0, 1), p.stdout + p.stderr)
    refused({"gate": 'check "a" x\nGATE_TRUSTED_JUDGE=1 check "b" y\n'}, "gate", label="a PR's own gate")
    refused({"scripts/gate/gate-rules.py": two_key.replace('JUDGE_RULES = ("gatefile", "rulesfile", "workflows")',
                                                   'JUDGE_RULES = ("gatefile", "rulesfile", "workflows", "settings")', 1)
             + "\n"}, "scripts/gate/gate-rules.py", label="a PR's own rules")
    refused({"scripts/gate/gate-rules.sha256": "pin2  gate-rules.py\n", ".github/workflows/gate.yml": "on: push\n"},
            "scripts/gate/gate-rules.sha256", label="the pin")
    repo, b = r.repo(judge, {".github/workflows/gate.yml": "on: push\n"})
    (repo / "scripts/gate/gate-rules.sha256").unlink()
    p = jrun(repo, b, ci=True, head="headsha", **TJ)
    check("TJ refused: the pin gone from the tree", "trusted judge refused: scripts/gate/gate-rules.sha256 is not "
          "the base's copy" in p.stdout and p.returncode in (0, 1), p.stdout + p.stderr)
    repo, b = r.repo({k: v for k, v in judge.items() if k != "gate"}, {"gate": "check x\n", ".github/workflows/gate.yml": "on: push\n"})
    p = jrun(repo, b, ci=True, head="headsha", **TJ)
    check("TJ refused: a gate the base never had", "trusted judge refused: gate is not the base's copy" in p.stdout
          and p.returncode in (0, 1), p.stdout)
    repo, b = r.repo(judge, {"scripts/gate/fnmatch.py": "print('PLANTED')\n", ".github/workflows/gate.yml": "on: push\n"})
    p = jrun(repo, b, overlay=JUDGE, ci=True, head="headsha", **TJ)
    check("TJ refused: a module the PR added beside the rules (Python would import it)",
          "trusted judge refused: scripts/gate/fnmatch.py is not the base's copy" in p.stdout
          and p.returncode in (0, 1), p.stdout + p.stderr)
    p = jrun(repo, b, ci=True, head="headsha")
    check("a module beside the rules never runs (its folder is off the import path)",
          "PLANTED" not in p.stdout + p.stderr and "review=not-asked" in allr(p), p.stdout + p.stderr)
    repo, b = r.repo(judge, {".github/workflows/gate.yml": "on: push\n"})
    (repo / "scripts/gate/json").mkdir()
    (repo / "scripts/gate/json/__init__.py").write_text("print('PLANTED')\n")
    (repo / "scripts/gate/__pycache__").mkdir()
    (repo / "scripts/gate/__pycache__/x.pyc").write_bytes(b"c")
    p = jrun(repo, b, ci=True, head="headsha", **TJ)
    check("TJ refused: an untracked package beside the rules",
          "trusted judge refused: scripts/gate/json/__init__.py is not the base's copy" in p.stdout
          and p.returncode in (0, 1), p.stdout + p.stderr)
    shutil.rmtree(repo / "scripts/gate/json")
    os.symlink("/tmp", repo / "scripts/gate/lnk")
    p = jrun(repo, b, ci=True, head="headsha", **TJ)
    check("TJ refused: a symlinked folder beside the rules", "trusted judge refused: scripts/gate/lnk is not the "
          "base's copy" in p.stdout and p.returncode in (0, 1), p.stdout + p.stderr)
    (repo / "scripts/gate/lnk").unlink()
    p = jrun(repo, b, ci=True, head="headsha", **TJ)
    check("TJ: a __pycache__ beside the rules is not counted", "judge=CI workflow gate step" in allr(p)
          and p.returncode == 0, p.stdout + p.stderr)
    # .github#24: in this repository the rules sit in scripts/ beside other scripts. Only what Python could import
    # from the folder (a module or package with a name import can spell) is the judge; other files are not.
    here = {**judge, "scripts/gate/setup-repo.sh": "s\n", "scripts/gate/test-gate-rules.py": "t\n",
            "scripts/gate/social-preview/card.html": "c\n", "scripts/gate/README.md": "r\n"}
    repo, b = r.repo(here, {"scripts/gate/setup-repo.sh": "s2\n", "scripts/gate/test-gate-rules.py": "t2\n",
                            "scripts/gate/social-preview/card.html": "c2\n", "scripts/gate/new.sh": "n\n",
                            ".github/workflows/gate.yml": "on: push\n"})
    p = jrun(repo, b, ci=True, head="headsha", **TJ)
    check("#24: a script beside the rules that Python cannot import leaves the judge trusted",
          "trusted judge refused" not in p.stdout and "judge=CI workflow gate step" in allr(p), p.stdout)
    for planted in ("scripts/gate/fnmatch.pyc", "scripts/gate/fnmatch.cpython-39-darwin.so",
                    "scripts/gate/fnmatch.abi3.so", "scripts/gate/json/decoder.py"):
        repo, b = r.repo(judge, {planted: "x\n", ".github/workflows/gate.yml": "on: push\n"})
        p = jrun(repo, b, ci=True, head="headsha", **TJ)
        check(f"#24: {planted.rsplit('/', 1)[-1]} beside the rules still refuses the judge",
              f"trusted judge refused: {planted} is not the base's copy" in p.stdout, p.stdout)
    repo, b = r.repo(judge, {".github/workflows/gate.yml": "on: push\n"})
    os.chmod(repo / "gate", 0)
    p = jrun(repo, b, ci=True, head="headsha", **TJ)
    os.chmod(repo / "gate", 0o644)
    check("TJ refused: a comparison that fails is a refusal, not trust",
          "trusted judge refused: cannot compare the judge with the base" in p.stdout and " judge=" not in allr(p)
          and p.returncode in (0, 1), p.stdout + p.stderr)
    wf = ".github/workflows/a\nneeds-calvin=none review=not-asked"
    repo, b = r.repo({**judge, wf: "run: ./gate\n"}, {wf: "on: push\n"})
    p = jrun(repo, b, **TJ)
    check("TJ: a newline in a path stays on the tag's line",
          last(p).startswith("needs-calvin=none review=not-asked judge=CI workflow gate step removed or changed (.github/workflows/a\\x0a")
          and [l for l in p.stdout.splitlines() if l.startswith("needs-calvin=")][-1] == last(p)
          and last(p).endswith(")"), p.stdout)
    repo, b = r.repo({**judge, wf: "run: ./gate\n"}, {wf: "on: push\n"})
    p = r.run(repo, b)
    check("a newline in a path never ends the reason as none", last(p).startswith(
          "needs-calvin=CI workflow gate step removed or changed (.github/workflows/a\\x0aneeds-calvin=none"), p.stdout)
    # .github#23: ./gate cuts the reason with ${reason% review=*} (the last " review="), orch.py with
    # .split(' review=')[0] (the first). A reason or tag must hold no " review=" of its own, or one of them errs.
    wf = ".github/workflows/a review=x judge=y.yml"
    repo, b = r.repo({**judge, wf: "run: ./gate\n"}, {wf: "on: push\n"})
    for label, p in (("a reason", r.run(repo, b)), ("a judge tag", jrun(repo, b, **TJ))):
        line = last(p)
        reason = line[len("needs-calvin="):]
        check(f"#23: a path holding \" review=\" in {label} leaves one field cut, read either way",
              line.count(" review=") == 1 and line.count(" judge=") <= 1
              and reason.rsplit(" review=", 1)[0] == reason.split(" review=")[0]
              and "a\\x20review=x\\x20judge=y.yml" in line, p.stdout)
    repo, b = r.repo(judge, {".github/workflows/gate.yml": "on: push\n"})
    (repo / "pin-copy").write_text((repo / "scripts/gate/gate-rules.sha256").read_text())
    (repo / "scripts/gate/gate-rules.sha256").unlink()
    os.symlink(repo / "pin-copy", repo / "scripts/gate/gate-rules.sha256")
    p = jrun(repo, b, ci=True, head="headsha", **TJ)
    check("TJ refused: a judge file swapped for a symlink, same bytes behind it",
          "trusted judge refused: scripts/gate/gate-rules.sha256 is not the base's copy" in p.stdout
          and p.returncode in (0, 1), p.stdout + p.stderr)
    mark = r.dir / "mark"
    mark.mkdir(exist_ok=True)
    (mark / "fnmatch.py").write_text(
        "print('KEPT')\nimport importlib.util, sysconfig\n"
        "_s = importlib.util.spec_from_file_location('_f', sysconfig.get_paths()['stdlib'] + '/fnmatch.py')\n"
        "_m = importlib.util.module_from_spec(_s)\n_s.loader.exec_module(_m)\nfnmatchcase = _m.fnmatchcase\n")
    p = subprocess.run([sys.executable, "-I", "-c", "import runpy, sys; sys.path.insert(0, sys.argv[1]); "
                        "sys.argv = ['gate-rules.py', '--base', sys.argv[3]]; "
                        "runpy.run_path(sys.argv and __import__('os').environ['T'], run_name='__main__')",
                        str(mark), "x", b], cwd=repo, env={"PATH": "/usr/bin:/bin", "T": str(tool)},
                       capture_output=True, text=True, timeout=60)
    check("an isolated run (-I) keeps its import path whole", "KEPT" in p.stdout and "needs-calvin=" in p.stdout,
          p.stdout + p.stderr)
    p = r.run(repo, b, ci=True, head="headsha", **TJ)
    check("TJ refused: a rules file outside the repository",
          "trusted judge refused: this rules file is outside the repository" in p.stdout and p.returncode in (0, 1),
          p.stdout)
    p = jrun(repo, b, ci=True, head="headsha", GATE_TRUSTED_JUDGE="true")
    check("TJ: only the value 1 asks; anything else is today's output",
          last(p).startswith("needs-calvin=CI workflow gate step") and " judge=" not in last(p)
          and "trusted judge" not in p.stdout and p.returncode == 0, p.stdout)
    p = jrun(repo, b)
    check("TJ unset: no tag, no trusted-judge line",
          last(p).startswith("needs-calvin=CI workflow gate step") and " judge=" not in last(p) and "trusted judge" not in p.stdout, p.stdout)


def base_cases(r: Rig, tool: Path) -> None:
    print("-- bytes that are not UTF-8 (F7) --")
    repo, b = r.repo({"a.txt": "a\n"}, {})
    (repo / "font.woff2").write_bytes(b"wOF2\x88\xff\x00\x9c\ntoken=" + FAKE_SECRET.encode() + b"\n")
    commit_all(repo)
    p = r.run(repo, b)
    check("a font's non-UTF-8 bytes neither crash the run nor hide a secret",
          p.returncode == 3 and "font.woff2:2 github token" in p.stdout, p.stdout + p.stderr)
    repo, b = r.repo({"a.txt": "a\n"}, {})
    odd = b"caf\xe9-\x88.txt"   # latin-1, not UTF-8: git keeps such a name as bytes
    blob = subprocess.run(["git", "-C", str(repo), "hash-object", "-w", "--stdin"], capture_output=True, check=True,
                          input=b"token=" + FAKE_SECRET.encode() + b"\n").stdout.strip()
    subprocess.run([b"git", b"-C", str(repo).encode(), b"update-index", b"--add", b"--cacheinfo",
                    b"100644," + blob + b"," + odd], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "odd name"], check=True, capture_output=True)
    p = r.run(repo, b, PYTHONIOENCODING="utf-8:strict")   # stdout as in CI (LANG=C.UTF-8), not the C locale's escapes
    check("a file whose name is not UTF-8 is still scanned, and its name printed escaped",
          p.returncode == 3 and "github token" in p.stdout and "scan hit (1)" in allr(p) and "Traceback" not in p.stderr,
          p.stdout + p.stderr)

    print("-- no GitHub review is read --")
    repo, b = r.repo({"a.txt": "a\n", "b.txt": "b\n"}, {}, delete=("b.txt",))
    for ev_name in ("pull_request", "pull_request_review", "push", "merge_group", "workflow_dispatch"):
        p = r.run(repo, b, ci=True, head="H2", GITHUB_EVENT_NAME=ev_name, GATE_GITHUB_TOKEN="x")
        check(f"a deletion on a {ev_name} run: a flag, no wait (exit 0, review=not-asked)",
              p.returncode == 0 and last(p) == "needs-calvin=none review=not-asked" and "deletes 1" in flags(p),
              p.stdout + p.stderr)
    p = r.run(repo, b, ci=True, head="H2", event=[])
    check("an unreadable PR event changes nothing when --base is given (exit 0)", p.returncode == 0, p.stdout + p.stderr)
    p = r.run(repo, b, args=("--frobnicate",))
    check("an unknown argument fails closed (exit 2)", p.returncode == 2, p.stderr)
    src = TOOL.read_text()
    check("the rules file holds no HTTP, token or review code",
          not any(w in src for w in ("urllib", "http.client", "GATE_GITHUB", "def review", "def api")), "found one")

    print("-- the default base (F12) --")
    local, pr, f = merges(r)
    p = r.run(local, None)
    check("a local head that merged main is measured from the merge-base, not its old tip",
          p.returncode == 0 and "rule deleted: 0" in p.stdout and last(p) == "needs-calvin=none review=not-asked",
          p.stdout + p.stderr)
    p = r.run(local, None, GITHUB_EVENT_NAME="pull_request")
    check("...and a PR event name outside Actions changes nothing", p.returncode == 0 and "rule deleted: 0" in p.stdout,
          p.stdout + p.stderr)
    p = r.run(local, None, ci=True, head="H", GITHUB_EVENT_NAME="push")
    check("...nor a non-PR event in Actions: merge-base", p.returncode == 0 and "rule deleted: 0" in p.stdout,
          p.stdout + p.stderr)
    for ev_name in ("pull_request", "pull_request_review"):
        p = r.run(pr, None, ci=True, head=f, GITHUB_EVENT_NAME=ev_name)
        check(f"GitHub's {ev_name} merge of the event's head is measured from HEAD^1",
              p.returncode == 0 and "rule deleted: 0" in p.stdout,
              p.stdout + p.stderr)
    p = r.run(pr, None, ci=True, head="0" * 40)
    check("a merge of some other head fails closed (exit 2, pass --base)",
          p.returncode == 2 and "pass --base" in p.stderr and "rule " not in p.stdout, p.stdout + p.stderr)
    p = r.run(local, None, ci=True, head=f)
    check("a PR event whose HEAD is a merged-main branch head fails closed (exit 2)",
          p.returncode == 2 and "pass --base" in p.stderr, p.stdout + p.stderr)
    repo, b = r.repo({"a.txt": "a\n"}, {"a.txt": "a\nb\n"})
    p = r.run(repo, None, ci=True, head="H")
    check("a PR event on a one-parent HEAD fails closed (exit 2)",
          p.returncode == 2 and "pass --base" in p.stderr, p.stdout + p.stderr)
    p = r.run(pr, None, ci=True, event={"pull_request": {"number": 7}})
    check("an event with no head sha fails closed (exit 2)",
          p.returncode == 2 and "pass --base" in p.stderr, p.stdout + p.stderr)
    p = r.run(pr, None, ci=True, head=f, GITHUB_EVENT_PATH=str(r.dir / "no-such-event.json"))
    check("an event file that cannot be read fails closed (exit 2)",
          p.returncode == 2 and "pass --base" in p.stderr, p.stdout + p.stderr)
    p = r.run(local, "main", ci=True, head="H")
    check("an explicit --base is used as given, in CI too", p.returncode == 0 and "rule deleted: 0" in p.stdout,
          p.stdout + p.stderr)

    print("-- the base --")
    p = subprocess.run([sys.executable, str(tool), "--base", "no-such-rev"], cwd=repo, capture_output=True,
                       text=True, env={"PATH": "/usr/bin:/bin"})
    check("a bad base fails closed (exit 2)", p.returncode == 2 and "undecided" in p.stderr, p.stderr)


# Each section has its own repositories, so the sections can run side by side.
SECTIONS = {"basics": basics_cases, "settings": settings_cases, "gitignore": gitignore_cases, "guards": guards_cases,
            "gatefiles": gatefiles_cases, "judge": judge_cases, "base": base_cases}


def run_suite(tool: Path, names) -> None:
    for name in names:
        r = Rig(tool)
        try:
            SECTIONS[name](r, tool)
        finally:
            r.close()


MUTATIONS = [
    ("binaries not listed", "            binaries.append(f", "            pass  # "),
    ("binary size wrong", "'cat-file', '-s'", "'cat-file', '-t'"),
    ("deletes ignored", "    if deleted:\n        hits.append", "    if False:\n        hits.append"),
    ("memory limit off by one", "    if mem > MAX_MEMORY:", "    if mem >= MAX_MEMORY:"),
    ("--memory ignored", "                memory.append(argv[i + 1])", "                pass"),
    ("--memory read as the base", '            if argv[i] == "--base":', "            if True:"),
    ("one grep for each occurrence", "@functools.lru_cache(maxsize=None)   # one git grep", "# one git grep"),
    ("settings: a wrong type not named", "            wrong.add((name, place", "            set().add((name, place"),
    ("settings: a changed wrong type passes", "json.dumps(value, sort_keys=True)))", "0))"),
    ("settings: a wrong type taken away passes", "after[3] ^ known", "after[3] - known"),
    ("settings: a wrong type that moves passes", "wrong.add((name, place, ", "wrong.add((name, (), "),
    ("settings: a wrong type over a base that is not JSON passes", "if isinstance(after, tuple):\n            known", "if isinstance(after, tuple) and before != \"unreadable\":\n            known"),
    ("settings: a wrong matcher not named", "            part(g, \"matcher\", str,", "            0 and part(g, \"matcher\", str,"),
    ("settings: a wrong statusLine command not named", "    part(status, \"command\", str,", "    0 and part(status, \"command\", str,"),
    ("settings: null and its text are one", '"\\0" + json.dumps', "json.dumps"),
    ("settings: a wrong type crashes", "not isinstance(value, kind):", "False:"),
    ("guards: a nested settings.json counts", ' and "/" not in path:\n                guards', ":\n                guards"),
    ("secret scan off", "                if rx.search(text):\n                    found.append",
     "                if False:\n                    found.append"),
    ("identifiers in the base not excused", " and not in_base(base, rx, m.group(0))]", "]"),
    ("removed lines scanned too", "            if not hunk or not line.startswith(\"+\"):",
     "            if not hunk or line.startswith(\"@\"):"),
    ("the secret value printed", "                    found.append(f\"{path}:{n} {kind}\")",
     "                    found.append(f\"{path}:{n} {kind} {text}\")"),
    ("a changed line printed with the secret in it", "        found_here = [quiet(base, f, changed) for f in found_here]\n", ""),
    ("quiet: a removed secret printed", 'for rev in (base, "HEAD")', 'for rev in ("HEAD",)'),
    ("quiet: an added secret printed", 'for rev in (base, "HEAD")', "for rev in (base,)"),
    ("quiet: a new identifier printed", '\n        or bool(new_identifiers(base, show("HEAD", path) or ""))', "\n        or False"),
    ("quiet: every line withheld", "    if path and holds_secret(base, path):", "    if path:"),
    ("renames detected", "\"-z\", \"--no-renames\", \"--diff-filter=D\"", "\"-z\", \"--find-renames\", \"--diff-filter=D\""),
    ("secrets excused like identifiers", "                if rx.search(text):\n                    found",
     "                if rx.search(text) and not in_base(base, rx.search(text).group(0)):\n                    found"),
    ("safe emails widened to every .test-less address", "\\.(test|invalid|example))$", "\\.(test|invalid|example|sg))$"),
    ("safe domains unanchored", "|\\.(test|invalid|example))$\", re.I)", "|\\.(test|invalid|example)$)\", re.I)"),
    ("line numbers count removed lines", "            if not hunk or not line.startswith(\"+\"):\n                continue",
     "            if not hunk or not line.startswith(\"+\"):\n                n += line.startswith(\"-\")\n                continue"),
    ("scan reads the header lines", "            if not hunk or not line.startswith(\"+\"):",
     "            if not line.startswith(\"+\"):"),
    ("scan splits on every line break", "base, \"HEAD\", \"--\", path).split(\"\\n\"):",
     "base, \"HEAD\", \"--\", path).splitlines():"),
    ("binary files skipped", "\"-U0\", \"--text\", ", "\"-U0\", "),
    ("noreply@ at any domain (F9)", "(^noreply@(anthropic\\.com|github\\.com)|", "(^noreply@|"),
    ("base match by substring (F5)", "    return p.returncode == 0 and any(", "    return p.returncode == 0 or any("),
    ("unknown argument ignored","            return 2\n    try:", "            i += 1\n            continue\n    try:"),
    ("any 2-parent HEAD is the PR merge (F12)", "        parents = git(\"rev-list\", \"--parents\", \"-n\", \"1\", \"HEAD\").split()\n        if len",
     "        pass\n    parents = git(\"rev-list\", \"--parents\", \"-n\", \"1\", \"HEAD\").split()\n    if len(parents) == 3:\n        return parents[1]\n    if True:\n        if len"),
    ("HEAD^1 outside Actions (F12)", "    if os.environ.get(\"GITHUB_ACTIONS\") == \"true\" and os.environ.get(\"GITHUB_EVENT_NAME\")",
     "    if os.environ.get(\"GITHUB_EVENT_NAME\")"),
    ("HEAD^1 under any CI event (F12)", "    if os.environ.get(\"GITHUB_ACTIONS\") == \"true\" and os.environ.get(\"GITHUB_EVENT_NAME\") in (\n            \"pull_request\", \"pull_request_review\"):",
     "    if os.environ.get(\"GITHUB_ACTIONS\") == \"true\":"),
    ("HEAD^2 not checked (F12)", "if len(parents) == 3 and parents[2] == head:", "if len(parents) == 3:"),
    ("git output decoded strictly (F7)", "encoding=\"utf-8\", errors=\"surrogateescape\")", "encoding=\"utf-8\")"),
    ("odd bytes replaced, not carried (F7)", "encoding=\"utf-8\", errors=\"surrogateescape\")",
     "encoding=\"utf-8\", errors=\"replace\")"),
    ("odd path printed strictly (F7)", "    sys.stdout.reconfigure(errors=\"backslashreplace\")", "    pass"),
    ("settings: deny loss ignored", "settings += [f\"{path} deny rule lost: {d}\" for d in sorted(before[0] - after[0])]",
     "pass"),
    ("settings: hook loss ignored", "settings += [f\"{path} hook lost or changed: {e} {m!r}\" for e, m, _ in sorted(before[1] - after[1])]",
     "pass"),
    ("settings: a new hook ignored", "settings += [f\"{path} hook new: {e} {m!r}\" for e, m, _ in sorted(after[1] - before[1])]",
     "pass"),
    ("settings: a new file's hooks ignored", "            before = (set(), set(), \"\", set())\n", "            continue\n"),
    ("settings: a hook with no command unread", "event, i, j) or word(h)", "event, i, j)"),
    ("settings: statusLine ignored", "        if before[2] and before[2] != after[2]:", "        if False:"),
    ("settings: unparseable head passes", "\n        if not isinstance(after, tuple):\n", "\n        if after is None:\n"),
    ("settings: a new file that is not JSON is read", "            if not isinstance(after, tuple):\n", "            if after is None:\n"),
    ("settings: never fires", "            hits.append((name, f\"{reason}", "            0 and hits.append((name, f\"{reason}"),
    ("gitignore: secret words off", "(SECRET_WORDS.search(rule) or rule.endswith", "(False or rule.endswith"),
    ("gitignore: whole tree allowed", "or rule.endswith((\"/**\", \"/*\")))", "or False)"),
    ("gitignore: dropped ignores allowed", "            elif line[0] == \"-\" and not rule.startswith(\"!\"):", "            elif False:"),
    ("gitignore: comments count", "            if not rule or rule.startswith(\"#\"):", "            if not rule:"),
    ("gitignore: removing a whitelist line fires", "            elif line[0] == \"-\" and not rule.startswith(\"!\"):",
     "            elif line[0] == \"-\":"),
    ("gitignore: an own new file needs no adding", "    return path in added and not SECRET_FOLDER", "    return not SECRET_FOLDER"),
    ("gitignore: an own new file is flagged by its words", "            if line[0] == \"+\" and rule.startswith(\"!\") and own_new_file(path, rule, added):", "            if False:"),
    ("gitignore: a wildcard counts as one file", " or re.search(r\"[*?\\[\\\\]\", pat):", ":"),
    ("gitignore: a bare name counts as one file", "    if \"/\" not in pat or pat", "    if pat"),
    ("gitignore: a nested .gitignore read as the root's", "    folder = ignore_file.rpartition(\"/\")[0]", "    folder = \"\""),
    ("gitignore: a credential store of the change's own passes", " and not SECRET_FILE.search(name)", ""),
    ("gitignore: any ending of a new file is safe", " and bool(SAFE_NAME.search(name))", ""),
    ("gitignore: a .toml is not safe", "|toml|plist)$", "|plist)$"),
    ("gitignore: a .plist is not safe", "|toml|plist)$", "|toml)$"),
    ("gitignore: no word on how to fix the line", "        if any(\" un-ignores \" in f for f in found_here):", "        if False:"),
    ("gitignore: the fix shown for a dropped line too", "        if any(\" un-ignores \" in f for f in found_here):", "        if found_here:"),
    ("gitignore: a tool ending in -history is a store", "(^|[._])history$", "(^|[._-])history$"),
    ("gitignore: a shell's history of the change's own passes", "(^|[._])history$", "(^|[.])history$"),
    ("gitignore: a prefix hides a store's name", 'r"|[._-](" + SECRET_STORE', 'r"|^(" + SECRET_STORE'),
    ("gitignore: a settings file's path is not read for secret words", "    if SETTINGS.search(name) and ", "    if False and "),
    ("gitignore: a settings file's folders are not read", 'NO_SECRET.sub("", path))', 'NO_SECRET.sub("", name))'),
    ("gitignore: a .plist is no settings file", 'SETTINGS = re.compile(r"\\.(toml|plist)$"', 'SETTINGS = re.compile(r"\\.(toml)$"'),
    ("gitignore: the folder 1Password/ is a secret word", 'r"(^|/)1password(?=/)|', 'r"'),
    ("gitignore: any 1password name is fine", "1password(?=/)|", "1password|"),
    ("gitignore: a tool's -history is a secret word", '|(?<=[a-z0-9])-history(?=\\.\\w+$)"', '"'),
    ("gitignore: a shell's _history.toml is fine", "(?<=[a-z0-9])-history", "(?<=[a-z0-9])[_-]history"),
    ("gitignore: a passwords folder is no folder of secrets", "cookies?|passwords?)([._-]", "cookies?)([._-]"),
    ("gitignore: a bare store name of the change's own passes", 'r"|^\\.?(" + SECRET_STORE + r"(\\.\\w+)?$"', 'r""'),
    ("gitignore: a `_` hides a store's name", 'r"|[._-](" + SECRET_STORE', 'r"|[.-](" + SECRET_STORE'),
    ('gitignore: a `_` suffix hides a secrets folder', 'passwords?)([._-][^/]*)?)/', 'passwords?)([.-][^/]*)?)/'),
    ('gitignore: a secret in the singular is no store', 'SECRET_STORE = r"credentials?|secrets?|', 'SECRET_STORE = r"credentials?|secrets|'),
    ('gitignore: -history counts before a second extension', '-history(?=\\.\\w+$)', '-history(?=\\.\\w+)'),
    ('gitignore: -history counts anywhere in a name', '-history(?=\\.\\w+$)', '-history'),
    ("gitignore: a suffix hides a secrets folder", "passwords?)([._-][^/]*)?)/", "passwords?))/"),
    ("gitignore: a script counts as a store", 'CODE = r"py|', 'CODE = r"none|'),
    ("gitignore: a login file of the change's own passes", 'r"|^[._](" + LOGIN_FILE', 'r"|^[._](none" + LOGIN_FILE'),
    ("gitignore: a login file is no secret word", 'r"|[._](" + LOGIN_FILE', 'r"|[._](none" + LOGIN_FILE'),
    ("gitignore: a prefix hides a secrets folder", 'SECRET_FOLDER = re.compile(r"(^|[/._-])(', 'SECRET_FOLDER = re.compile(r"(^|/)('),
    ("gitignore: a secrets folder of the change's own passes", " and not SECRET_FOLDER.search(path)", ""),
    ("gitignore: any changed file counts as added", "\"--diff-filter=A\", base", "\"--diff-filter=d\", base"),
    ("unignore: never fires", "        out.append((\"unignore\", opened,", "        out.append((\"unignore\", [],"),
    ("unignore: on without the option", "    base, memory, block_unignore = None, [], False", "    base, memory, block_unignore = None, [], True"),
    ("unignore: the option ignored", "            block_unignore = True", "            block_unignore = False"),
    ("unignore: a flag, not a fail", "FAIL_RULES = (\"scan\", \"guards\", \"unignore\")", "FAIL_RULES = (\"scan\", \"guards\")"),
    ("eyes: settings blocks no one", "EYES_RULES = (", "EYES_RULES = (\"settings\", "),
    ("eyes: a gate change is red again", "EYES_RULES = (\"gatefile\", ", "EYES_RULES = ("),
    ("eyes: a rules change is red again", "EYES_RULES = (\"gatefile\", \"rulesfile\", ", "EYES_RULES = (\"gatefile\", "),
    ("eyes: a workflow change is red again", "EYES_RULES = (\"gatefile\", \"rulesfile\", \"workflows\")", "EYES_RULES = (\"gatefile\", \"rulesfile\")"),
    ("guards: any test beside counts", "(named or [p for p in head_files + changed if here(p)])",
     "([p for p in head_files + changed if here(p)])"),
    ("guards: statusLine not read", "[c for _, _, c in side[1]] + [side[2]]", "[c for _, _, c in side[1]]"),
    ("guards: base settings only", "        for side in (before, after):\n", "        for side in (before,):\n"),
    ("gatefile: additions fire", "            if line.startswith(\"-\") and not line.startswith(\"---\"):",
     "            if line[:1] in \"+-\" and not line.startswith((\"---\", \"+++\")):"),
    ("gatefile: never fires", "    if \"gate\" in changed:", "    if False:"),
    ("rulesfile: pin not counted", "in (\"gate-rules.py\", \"gate-rules.sha256\")]", "in (\"gate-rules.py\",)]"),
    ("workflows: never fires", "    for path in [p for p in changed if p.startswith(\".github/workflows/\")]:", "    for path in []:"),
    ("workflows: all of .github", "    for path in [p for p in changed if p.startswith(\".github/workflows/\")]:",
     "    for path in [p for p in changed if p.startswith(\".github/\")]:"),
    # Round 5 (the orchestrator's root fix): the gate's workflow file fails closed but for comments and whitespace.
    ('workflows: only lines naming the gate are hard', 'for sign, text in code_changes(minus, plus)]',
     'for sign, text in code_changes(minus, plus) if GATE_WORD.search(text)]'),
    ('workflows: comment lines count', 'x.strip() and not x.lstrip().startswith("#")]',
     'x.strip()]'),
    ('workflows: blank lines count', 'if x.strip() and not x.lstrip()',
     'if not x.lstrip()'),
    ('workflows: trailing whitespace counts', 'a.rstrip() == b.rstrip():',
     'a == b:'),
    ('workflows: indentation is whitespace', 'a.rstrip() == b.rstrip():',
     'a.strip() == b.strip():'),
    ('workflows: removed lines ignored', '        out += [("-", a)] if a is not None else []\n',
     ''),
    ('workflows: added lines ignored', '        out += [("+", b)] if b is not None else []\n',
     ''),
    ('workflows: the last hunk dropped', '.split("\\n") + ["@@"]:',
     '.split("\\n"):'),
    ("workflows: a gate file's other lines ignored", "        if not here:\n            other.append(path)", "        other.append(path)"),
    ("hard rules exit 0", "    return 3 if fail else 1 if any(h[0] not in EYES_RULES for h in hard) else 0", "    return 3 if fail else 0"),
    ("blocked rules exit 1", "    return 3 if fail else 1 if any(h[0] not in EYES_RULES for h in hard) else 0", "    return 1 if fail or hard else 0"),
    ("blocked rules lose to hard", "    return 3 if fail else 1 if any(h[0] not in EYES_RULES for h in hard) else 0", "    return 1 if any(h[0] not in EYES_RULES for h in hard) else 3 if fail else 0"),
    ("scan is advisory", "FAIL_RULES = (\"scan\", \"guards\", \"unignore\")", "FAIL_RULES = (\"guards\", \"unignore\")"),
    ("guards is advisory", "FAIL_RULES = (\"scan\", \"guards\", \"unignore\")", "FAIL_RULES = (\"scan\", \"unignore\")"),
    ("deleted is hard", "HARD_RULES = (\"settings\",", "HARD_RULES = (\"deleted\", \"settings\","),
    ("settings is advisory", "HARD_RULES = (\"settings\", ", "HARD_RULES = ("),
    ("hard lines not printed", "            print(plain(f\"hard: {rule}: {item}\"))", "            pass"),
    ("flags line dropped", "    print(f\"flags={plain(", "    0 and print(f\"flags={plain("),
    ("a review is asked again", "review=not-asked{tag}\")", "review=missing{tag}\")"),
    ("TJ: settings judged as a tag", "JUDGE_RULES = (\"gatefile\", \"rulesfile\", \"workflows\")",
     "JUDGE_RULES = (\"gatefile\", \"rulesfile\", \"workflows\", \"settings\")"),
    ("TJ: judge never compared", "        if now != blob(base, path):", "        if False:"),
    ("TJ: pin not compared", "    paths = [rel, os.path.join(folder, \"gate-rules.sha256\"), \"gate\"]",
     "    paths = [rel, \"gate\"]"),
    ("TJ: gate not compared", "    paths = [rel, os.path.join(folder, \"gate-rules.sha256\"), \"gate\"]",
     "    paths = [rel, os.path.join(folder, \"gate-rules.sha256\")]"),
    ("#24: every file beside the rules is the judge", "            files = [f for f in files if importable(f) and f.endswith(MODULE_SUFFIXES)]\n", ""),
    ("#24: only .py is a module", "MODULE_SUFFIXES = tuple(", "MODULE_SUFFIXES = (\".py\",) or tuple("),
    ("#24: folders beside the rules not walked", "            dirs[:] = [d for d in dirs if importable(d) and \".\" not in d]\n",
     "            dirs[:] = []\n"),
    ("TJ: a missing file on one side passes", "        if now != blob(base, path):",
     "        if now is not None and blob(base, path) is not None and now != blob(base, path):"),
    ("TJ: any value asks", "    if os.environ.get(\"GATE_TRUSTED_JUDGE\") != \"1\":", "    if not os.environ.get(\"GATE_TRUSTED_JUDGE\"):"),
    ("TJ: outside the repository allowed", "    if rel.startswith(\"..\" + os.sep) or rel == \"..\":", "    if False:"),
    ("TJ: tags still need Calvin", "    hits = [h for h in hits if h not in judged]\n", "    hits = hits\n"),
    ("TJ: no tag printed", "    tag = f\" judge={", "    tag = \"\" and f\" judge={"),
    ("TJ: a failed comparison trusted", "        trusted, refused = False, f\"cannot compare", "        trusted, refused = True, \"\" or f\"cannot compare"),
    ("TJ: an empty tag for none", "judged)) or 'none'}\"", "judged)) or ''}\""),
    ("TJ: no trusted-judge line", "        print(\"gate-rules: trusted judge: the base's", "        0 and print(\"gate-rules: trusted judge: the base's"),
    ("TJ: files beside the rules not compared", "        paths += [os.path.relpath(os.path.join(root, f), top) for f in sorted(files)]\n", ""),
    ("TJ: symlinked folders beside the rules not compared", "        paths += [os.path.relpath(os.path.join(root, d), top) for d in dirs if os.path.islink(os.path.join(root, d))]\n", ""),
    ("TJ: __pycache__ counted", "        dirs[:] = sorted(d for d in dirs if d != \"__pycache__\")", "        dirs[:] = sorted(dirs)"),
    ("control characters printed raw", "    return re.sub(r\"[\\x00-\\x1f\\x7f]|", "    return re.sub(r\"[\\x00]|"),
    ("#23: a field inside a reason printed raw", "| (?=[\\w-]+=)\"", "|\\x00\""),
    ("the rules file's folder left on the import path", "    del sys.path[0]\n", "    pass\n"),
    ("TJ: a symlinked judge file hashed through", "if os.path.isfile(here) and not os.path.islink(here) else", "if os.path.isfile(here) else"),
    ("an isolated run loses its first path entry", "sys.path and not sys.flags.isolated and not getattr(sys.flags, \"safe_path\", False):",
     "sys.path:"),   # both: from Python 3.11 on, -I sets safe_path too, so either check alone is enough
    ("gatefile: binary diff", "\"--text\", \"--no-textconv\", \"--no-color\", \"--no-ext-diff\",\n                        base, \"HEAD\", \"--\", \"gate\")",
     "\"--no-color\", \"--no-ext-diff\",\n                        base, \"HEAD\", \"--\", \"gate\")"),
    ("gatefile: textconv honoured", "\"--text\", \"--no-textconv\", \"--no-color\", \"--no-ext-diff\",\n                        base, \"HEAD\", \"--\", \"gate\")",
     "\"--text\", \"--no-color\", \"--no-ext-diff\",\n                        base, \"HEAD\", \"--\", \"gate\")"),
    ("gitignore: binary diff", "\"--text\", \"--no-textconv\", \"--no-color\", \"--no-ext-diff\",\n                        base, \"HEAD\", \"--\",\n",
     "\"--no-color\", \"--no-ext-diff\",\n                        base, \"HEAD\", \"--\",\n"),
    ("gitignore: textconv honoured", "\"--text\", \"--no-textconv\", \"--no-color\", \"--no-ext-diff\",\n                        base, \"HEAD\", \"--\",\n",
     "\"--text\", \"--no-color\", \"--no-ext-diff\",\n                        base, \"HEAD\", \"--\",\n"),
    ("TJ: refusal silent", "        print(f\"gate-rules: trusted judge refused: {refused}", "        0 and print(f\"gate-rules: trusted judge refused: {refused}"),
    ("a non-merge guessed from the merge-base (F12)","        raise RuntimeError(\"HEAD is not GitHub's merge of this PR's head: pass --base\")\n", ""),
]


def run_mutation(src: str, title: str, old: str, new: str) -> tuple[bool, str]:
    if old not in src:
        return False, f"STALE    {title}: anchor not found"
    d = Path(tempfile.mkdtemp(prefix="gate-rules-mut-"))
    try:
        (d / "gate-rules.py").write_text(src.replace(old, new, 1))
        p = subprocess.run([sys.executable, __file__, "--first", "--tool", str(d / "gate-rules.py")], capture_output=True,
                           text=True, timeout=600)
        red = next((x[len("  FAIL "):] for x in p.stdout.splitlines() if x.startswith("  FAIL ")), "")
        if p.returncode != 0 and red:
            return True, f"caught   {title} (by: {red[:90]})"
        return False, f"SURVIVED {title}" + (f" (the suite died: {p.stderr.strip()[-200:]})" if p.returncode else "")
    finally:
        shutil.rmtree(d, ignore_errors=True)


def run_mutations(part: str = "1/1") -> int:
    """Each planted defect must fail a case. Four run at once, each in its own folder; --part K/N runs every Nth."""
    k, n = (int(x) for x in part.split("/"))
    src, todo = TOOL.read_text(), MUTATIONS[k - 1::n]
    caught = 0
    with ThreadPoolExecutor(max_workers=4) as pool:
        for ok, line in pool.map(lambda m: run_mutation(src, *m), todo):
            print(line, flush=True)
            caught += ok
    print(f"\n{caught}/{len(todo)} mutations caught")
    return 0 if caught == len(todo) else 1


def main(argv: list[str]) -> int:
    if "--mutate" in argv:
        return run_mutations(argv[argv.index("--part") + 1] if "--part" in argv else "1/1")
    tool = Path(argv[argv.index("--tool") + 1]) if "--tool" in argv else TOOL
    global FIRST
    FIRST = "--first" in argv
    if FIRST or "--section" in argv:
        try:
            run_suite(tool, [argv[argv.index("--section") + 1]] if "--section" in argv else SECTIONS)
        except FirstFail:
            pass
        print(f"\n{PASSES} passed, {len(FAILS)} failed")
        return 1 if FAILS else 0
    passed = failed = 0
    with ThreadPoolExecutor(max_workers=4) as pool:
        for p in pool.map(lambda s: subprocess.run([sys.executable, __file__, "--tool", str(tool), "--section", s],
                                                   capture_output=True, text=True), SECTIONS):
            print(p.stdout.rpartition("\n\n")[0] + p.stderr, flush=True)
            count = re.search(r"^(\d+) passed, (\d+) failed$", p.stdout, re.M)
            passed += int(count[1]) if count else 0
            failed += int(count[2]) if count else 1   # a section that died counts as a failure
    print(f"\n{passed} passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
