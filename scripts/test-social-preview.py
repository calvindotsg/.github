#!/usr/bin/env python3
"""Tests for scripts/social-preview.sh, with stand-ins for cmux, gh, curl and sleep. No network, no browser.

    python3 scripts/test-social-preview.py

Not tested here, because each needs the real thing: what card.html looks like, cmux itself, the sign-in step, and
GitHub's upload protocol (the JavaScript upload_card sends). The language bar's own function runs under `node`.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = Path(sys.argv[sys.argv.index("--root") + 1]) if "--root" in sys.argv else HERE.parent
FAILS = []
LINES = threading.local()   # each section's own output, printed whole
SECTIONS = []

STUB = r'''#!/usr/bin/env python3
import json, os, re, struct, subprocess, sys
name, args, d = os.path.basename(sys.argv[0]), sys.argv[1:], os.environ["STUB"]
s = json.load(open(d + "/state"))
with open(d + "/calls", "a") as f:
    f.write(json.dumps([name, *[a[:200] for a in args]]) + "\n")
if name == "sleep":
    sys.exit(0)
if name == "curl":
    url = next(a for a in args if a.startswith("https://"))
    if "repository-images" in url:                       # is the card being served?
        print("200" if s["serving"] else "404", end="")
        sys.exit(28 if s["serving"] == "cut off" else 0)
    page = s["pages"].pop(0) if len(s["pages"]) > 1 else s["pages"][0]
    json.dump(s, open(d + "/state", "w"))
    if page == "down":
        sys.exit("curl: (6) Could not resolve host: github.com")
    host = {"default": "opengraph.githubassets.com/1/a", "card": "repository-images.githubusercontent.com/1/a",
            "old card": "repository-images.githubusercontent.com/1/old"}.get(page)
    print(f'<meta property="og:image" content="https://{host}">' if host else "<html></html>")
    sys.exit(0)
if name == "gh":
    if args[:2] == ["auth", "status"]:
        sys.exit(0)
    if s["gh"] == "down":
        sys.exit("error connecting to api.github.com")
    if "graphql" in args:
        first = int(re.search(r"languages\(first:(\d+)", " ".join(args)).group(1))
        meta = s["meta"]
        meta["languages"]["edges"] = meta["languages"]["edges"][:first]
        print(json.dumps({"data": {"repository": meta}}))
    else:
        r = subprocess.run(["jq", "-r", args[args.index("--jq") + 1]], text=True, capture_output=True,
                           input=json.dumps({"archived": s["meta"]["isArchived"], "private": s["meta"]["isPrivate"]}))
        print(r.stdout, end="")
    sys.exit(0)
if "open" in args:
    print('{"surface_id": "S"}')
elif "goto" in args and args[-1].startswith("file://"):
    open(d + "/card.html", "w").write(open(args[-1][7:]).read())
elif "screenshot" in args:
    w, h, size = s["png"]
    png = b"\x89PNG\r\n\x1a\n" + struct.pack(">I4sII", 13, b"IHDR", w, h)
    open(args[args.index("--out") + 1], "wb").write(png + b"new" + b"\0" * (size - len(png) - 3))
elif "eval" in args:
    js = args[-1]
    print(json.dumps(s["layout"]) if "barWanted" in js else
          '{"ok":true}' if "B64" in js and s["upload"] else '{"error":"no"}' if "B64" in js else '{"ok":true}')
'''

LAYOUT = {"barWanted": True, "barHeight": 7, "nameHeight": 90, "chipWanted": False, "chipHeight": 0}


def check(label, ok, detail=""):
    LINES.text.append(f"  {'ok  ' if ok else 'FAIL'} {label}" + ("" if ok else f"\n       got: {str(detail)[-900:]}"))
    if not ok:
        FAILS.append(label)


class Run:
    """One run in a copy of the tree whose images/ and images/dark/ hold a PNG that reads `old`. `pages` is what the
    public page names at each look, the last one for good; an upload looks once before it starts."""

    def __init__(self, *args, repos=("o/r",), overrides=None, languages=1, avatar=None, archived=False, private=False, **state):
        with tempfile.TemporaryDirectory(prefix="social-") as tmp:
            d = Path(tmp).resolve()
            (d / "bin").mkdir()
            for tool in ("cmux", "gh", "curl", "sleep"):
                (d / "bin" / tool).write_text(STUB)
                (d / "bin" / tool).chmod(0o755)
            (d / "tree/scripts").mkdir(parents=True)
            shutil.copy(ROOT / "scripts/social-preview.sh", d / "tree/scripts")
            images = d / "tree/social-preview/images"
            (images / "dark").mkdir(parents=True)
            shutil.copy(ROOT / "social-preview/card.html", d / "tree/social-preview")
            (d / "tree/social-preview/repos.json").write_text(json.dumps(overrides or {}))
            for p in ("r.png", "dark/r.png"):
                (images / p).write_text("old")
            edges = [{"size": 100, "node": {"name": f"L{i}", "color": "#3572A5"}} for i in range(languages)]
            meta = {"name": "r", "description": "d", "stargazerCount": 0, "isArchived": archived, "isPrivate": private,
                    "owner": {"avatarUrl": avatar}, "primaryLanguage": {"name": "L0", "color": "#3572A5"},
                    "languages": {"edges": edges}, "licenseInfo": None, "repositoryTopics": {"nodes": []}}
            (d / "state").write_text(json.dumps({"serving": True, "pages": ["default", "card"], "gh": "up", "upload": True,
                                                 "png": [1280, 640, 5000], "layout": LAYOUT, "meta": meta, **state}))
            (d / "calls").touch()
            p = subprocess.run(["bash", str(d / "tree/scripts/social-preview.sh"), *args, *repos], capture_output=True,
                               text=True, timeout=60, env={"PATH": f"{d}/bin:{os.environ['PATH']}", "HOME": str(d),
                                                           "STUB": str(d), "CMUX_WORKSPACE_ID": "W"})
            self.code, self.out = p.returncode, p.stdout + p.stderr
            calls = [json.loads(line) for line in (d / "calls").read_text().splitlines()]
            self.light, self.dark = ("new" if b"new" in (images / p).read_bytes() else "old" for p in ("r.png", "dark/r.png"))
            html = (d / "card.html").read_text() if (d / "card.html").exists() else ""
            found = re.search(r"/\*__CARD_DATA__\*/(.*?)/\*__END_CARD_DATA__\*/", html, re.S)
            self.card = json.loads(found.group(1).replace("<\\/", "</")) if found else None
        self.opened = any("open" in c for c in calls)
        self.evals = sum("eval" in c for c in calls)
        self.sleeps = [int(c[1]) for c in calls if c[0] == "sleep"]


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


@section("-- the normal run --")
def _():
    r = Run()
    check("upload, serving: exit 0, and the PNG is the new record", r.code == 0 and r.light == "new" and "serving after 0s" in r.out, r.out)
    r = Run("--render-only")
    check("--render-only writes the PNG and uploads nothing", r.code == 0 and r.light == "new" and r.evals == 1, r.out)
    r = Run(private=True)
    check("a private repository is skipped", r.code == 0 and "private" in r.out and r.evals == 0, r.out)


@section("-- a failed lookup is not 'no card set' (#52) --")
def _():
    r = Run(pages=["down"])
    check("verify: unknown, counted as not completed", r.code == 1 and "could not check" in r.out and "did not take" not in r.out, r.out)
    r = Run(pages=["default"])
    check("...a real default still says the upload did not take", r.code == 1 and "did not take" in r.out, r.out)
    r = Run(pages=["blank"])
    check("...a page that names no image is unknown too", r.code == 1 and "could not check" in r.out, r.out)
    r = Run("--remove", pages=["down"])
    check("--remove: unknown, exit 1", r.code == 1 and "not known" in r.out and "back to GitHub" not in r.out, r.out)
    check("...which is no abort", "ABORTED" not in r.out, r.out)
    r = Run("--remove", pages=["default"])
    check("...a real default: back to the generated card", r.code == 0 and "back to GitHub" in r.out, r.out)
    r = Run("--remove", pages=["card"])
    check("...still set: exit 1", r.code == 1 and "still set" in r.out, r.out)
    r = Run(upload=False, pages=["down"])
    check("a failed upload: unknown", r.code == 1 and "not known" in r.out and "nothing was set" not in r.out, r.out)
    r = Run(upload=False, pages=["default"])
    check("...a real default: nothing was set", r.code == 1 and "nothing was set" in r.out, r.out)
    r = Run(upload=False, pages=["default", "card"])
    check("...a card that landed anyway is verified", r.code == 0 and "a card IS set" in r.out, r.out)
    r = Run(upload=False, pages=["old card"])
    check("...the card from before is not the new one", r.code == 1 and "was not set" in r.out and r.light == "old", r.out)
    r = Run(upload=False, pages=["down", "card"])
    check("...and with no look before it, unknown", r.code == 1 and "not known" in r.out and r.light == "old", r.out)
    r = Run(upload=False, pages=["down"], repos=("o/r", "o/s"))
    check("...a run that goes on prints no abort", "--> o/s" in r.out and "ABORTED" not in r.out, r.out)
    r = Run(serving=False, pages=["default", "card", "down"])
    check("a revert that cannot be checked is not called done", r.code == 1 and "MAY STILL HAVE" in r.out and "is back on" not in r.out, r.out)
    r = Run(serving=False, pages=["default", "card", "default"])
    check("...one that can be is", r.code == 1 and "is back on the generated card" in r.out, r.out)
    r = Run(serving=False, pages=["card"])
    check("...and one that failed says so", r.code == 1 and "STILL HAS THE BROKEN CARD" in r.out, r.out)


@section("-- --serve-timeout (#53) --")
def _():
    for bad in ("0", "00", "2m"):
        r = Run("--serve-timeout", bad)
        check(f"{bad} is refused before anything opens", r.code == 1 and "--serve-timeout" in r.out and not r.opened, r.out)
    r = Run("--serve-timeout", "25", serving=False, pages=["default", "card", "default"])
    check("25 waits 25 seconds, not 30", r.sleeps == [10, 10, 5] and "after 25s" in r.out, (r.sleeps, r.out))
    r = Run("--serve-timeout", "1", serving="cut off", pages=["default", "card", "default"])
    check("a 200 that times out is not serving", r.code == 1 and "NOT serving" in r.out and r.light == "old", r.out)
    check("08 is eight, not octal", Run("--serve-timeout", "08", serving=False, pages=["default", "card", "default"]).sleeps == [8])


@section("-- the committed PNG changes only when the card is live (#54) --")
def _():
    check("not serving: the old PNG stays", Run(serving=False, pages=["default", "card", "default"]).light == "old")
    check("upload did not take: the old PNG stays", Run(pages=["default"]).light == "old")
    r = Run("--force", serving=False)
    check("--force: the card is set, so the PNG is replaced", r.light == "new" and r.code == 1, r.out)
    r = Run("--theme", "dark", "--render-only")
    check("--theme dark writes images/dark and leaves the light one", (r.light, r.dark) == ("old", "new"), r.out)
    check("...the light run leaves the dark one", Run("--render-only").dark == "old")
    r = Run("--theme", "dark", "--render-only", overrides={"o/r": {"theme": "light"}})
    check("...and a card repos.json sets to light never lands in images/dark", (r.light, r.dark) == ("new", "old"), r.out)


@section("-- --remove needs nothing that drawing does (#55) --")
def _():
    r = Run("--remove", gh="down", pages=["default"])
    check("metadata down: the removal still runs", r.code == 0 and r.evals == 1 and "back to GitHub" in r.out, r.out)
    check("...and prints no abort", "ABORTED" not in r.out, r.out)
    r = Run("--remove", gh="down", pages=["down"])
    check("...but not when the page is not public either: it may be private", r.code == 1 and r.evals == 0, r.out)
    r = Run("--remove", avatar="http://127.0.0.1:1/a.png", pages=["default"])
    check("avatar down: the removal still runs", r.code == 0 and r.evals == 1, r.out)
    for state in ("archived", "private"):
        r = Run("--remove", **{state: True})
        check(f"...and {state} is still skipped", r.code == 0 and state in r.out and r.evals == 0, r.out)
    check("--remove with --render-only is refused", Run("--remove", "--render-only").code == 1)


@section("-- the size ceiling fits the argument it travels in (#57) --")
def _():
    r = Run(png=[1280, 640, 700001])
    check("over it: refused with the reason, nothing uploaded", r.code == 1 and "command-line argument" in r.out and r.evals == 1, r.out)
    if sys.platform == "darwin":      # Linux caps one argument at 128 KB, and the script is for macOS
        r = Run(png=[1280, 640, 700000])
        check("at it: the upload command starts", r.code == 0 and r.light == "new", r.out)


@section("-- arguments are checked before anything opens (#58) --")
def _():
    for args, repos in ((("--theme", "drak"), ("o/r",)), ((), ("/r",)), ((), ("o/",)), ((), ("a/b/c",)), ((), ("o/r", "bad"))):
        r = Run(*args, repos=repos)
        check(f"{' '.join([*args, *repos])} is refused", r.code == 1 and not r.opened and "got: " in r.out, r.out)
    r = Run(overrides={"_comment": ["x"], "o/r": {"theme": "Dark"}})
    check("repos.json with theme Dark is refused", r.code == 1 and not r.opened and "got: Dark" in r.out, r.out)
    r = Run("--render-only", overrides={"_comment": ["x"], "o/r": {"theme": "dark", "install": "brew x </script>"}})
    check("repos.json's theme and install reach the card", r.card and (r.card["theme"], r.card["install"]) == ("dark", "brew x </script>"), r.out)
    card = Run("--render-only").card
    check("...and a repository with no entry gets a card without them", card and card["theme"] == "light" and "install" not in card, card)


@section("-- a bad picture stops the run --")
def _():
    for label, state in (("wrong size", {"png": [800, 600, 5000]}), ("collapsed language bar", {"layout": {**LAYOUT, "barHeight": 0}})):
        r = Run(**state)
        check(f"{label}: nothing is uploaded, the old PNG stays", r.code == 1 and r.evals == 1 and r.light == "old", r.out)
        check("...and the abort is reported, once", r.out.count("ABORTED") == 1, r.out)


@section("-- the language bar (#64, #65) --")
def _():
    check("12 languages: all 12 reach the card", len((Run("--render-only", languages=12).card or {}).get("languages", [])) == 12)
    page = (ROOT / "social-preview/card.html").read_text()
    found = [re.search(rf"^    function {name}\(.*?^    }}$", page, re.S | re.M) for name in ("parseHex", "langBar")]
    check("card.html has parseHex and langBar", all(found))
    js = "".join(m.group(0) for m in found) + "console.log(JSON.stringify(JSON.parse(process.argv[1]).map(langBar)))"
    bad, twelve, none = json.loads(subprocess.run(["node", "-e", js, json.dumps([
        [{"size": 1, "color": "red;}</style><script>"}], [{"size": 10, "color": "#3572A5"}] * 12, []])],
        capture_output=True, text=True, check=True).stdout)
    check("a colour that is not hex draws as the default", bad == '<span style="width:100.000%;background:#8A8A8F"></span>', bad)
    check("12 equal languages: 12 equal parts, in their colour", twelve.count("width:8.333%;background:#3572A5") == 12, twelve)
    check("no language, no bar", none == "")


with ThreadPoolExecutor(max_workers=4) as pool:
    for text in pool.map(lambda run: run(), SECTIONS):
        print(text, flush=True)
print(f"\n{len(FAILS)} failed")
sys.exit(1 if FAILS else 0)
