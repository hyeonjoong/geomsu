from __future__ import annotations

import argparse
import json
import sys

from . import __version__
from . import contract as ct
from .board import Board, BoardError
from .inspect import GitError

EXAMPLE = '''title = "Reject negative amounts"
details = "parse_amount('-3') should raise ValueError. Everything else stays as it is."

# Files the worker may not change. The desk restores them before checking.
# A file that does not exist yet can be listed too: then nobody can add it.
protect = ["tests/", "conftest.py", "pytest.ini", "pyproject.toml"]

# How many times a worker may hand in work (default 5).
attempts = 5

# Runs once in each fresh copy before a check. Leave it out if you need nothing.
# setup = "npm ci"

# A folder with files only you have, such as hidden tests. They are laid over the copy.
# attach = "../hidden-tests"

# Must fail now and pass when the work is done.
[[check]]
name = "negative amounts are rejected"
run = "python -c \\"import money; money.parse_amount('-3')\\" 2>&1 | grep -q ValueError"

# Must pass now and still pass afterwards.
[[check]]
name = "existing tests"
run = "python -m pytest -q"
before = "passes"
'''


def _checks(r: dict) -> None:
    for c in r["checks"]:
        print(f"  {'pass' if c['passed'] else 'FAIL'}  {c['name']}  ({c['seconds']} s{', ' + c['note'] if c['note'] else ''})")
        if not c["passed"] and c["output"]:
            print("\n".join("        " + x for x in c["output"].splitlines()[-12:]))
    if r.get("hidden_checks"):
        print(f"  hidden checks: {r['hidden_checks']['passed']} of {r['hidden_checks']['of']} passed")
    if r.get("protected_files_changed"):
        print(f"  protected files changed and restored: {', '.join(r['protected_files_changed'])}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="geomsu", description="A task board that checks finished work instead of believing it.")
    ap.add_argument("--version", action="version", version=__version__)
    ap.add_argument("--repo", default=".", help="any folder of the git repository (default: here)")
    sub = ap.add_subparsers(dest="cmd", required=True, metavar="COMMAND")

    def cmd(name, text, task=False):
        p = sub.add_parser(name, help=text, description=text)
        if task:
            p.add_argument("task", type=int)
        return p

    cmd("example", "print a contract to start from")
    cmd("post", "check a contract on the starting commit and freeze it").add_argument("contract")
    cmd("list", "list all tasks")
    cmd("show", "show one task", True)
    p = cmd("claim", "take a task", True)
    p.add_argument("--as", dest="worker", required=True, metavar="NAME")
    p = cmd("submit", "hand in a commit for inspection", True)
    p.add_argument("commit")
    p.add_argument("--token", required=True)
    p.add_argument("--summary", default="")
    cmd("release", "give a task back", True).add_argument("--token", required=True)
    cmd("cancel", "take a task off the board", True)
    p = cmd("receipts", "print inspection receipts as JSON lines")
    p.add_argument("task", type=int, nargs="?")
    cmd("recheck", "run the contract again on the last submitted commit", True)
    cmd("stats", "how often each worker's done was true")
    p = cmd("serve", "offer the board to agents over MCP")
    p.add_argument("--owner", action="store_true", help="also allow posting tasks and reading full receipts")
    a = ap.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    try:
        return run(a)
    except (BoardError, ct.ContractError, GitError) as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1


def run(a) -> int:
    if a.cmd == "example":
        print(EXAMPLE, end="")
        return 0
    b = Board(a.repo)
    if a.cmd == "post":
        c = ct.load(a.contract)
        print("Checking the contract on the starting commit...")
        t = b.post(c)
        print(f"Posted task {t['id']}: {t['title']}\nStarting commit {t['base'][:12]}, contract {t['contract_sha256'][:12]}")
        print("These fail now and must pass later. Look at the reasons: a file you forgot to commit also makes a check fail.")
        for c in t["failing_now"]:
            print(f"  {c['name']}" + (f" ({c['note']})" if c["note"] else ""))
            print("\n".join("        " + x for x in [x for x in c["output"].splitlines() if x.strip()][-3:] or ["(no output)"]))
    elif a.cmd == "list":
        for t in b.tasks():
            print(f"{t['id']:>4}  {t['state']:<10}  {t['title']}" + (f"  ({t['worker']})" if t.get("worker") else ""))
    elif a.cmd == "show":
        print(json.dumps(b.show(a.task), indent=2, ensure_ascii=False))
    elif a.cmd == "claim":
        t = b.claim(a.task, a.worker)
        print(f"Task {a.task} is yours until {t['until']}.\nStart from commit {t['base']}\nToken: {t['token']}")
    elif a.cmd == "submit":
        r = b.submit(a.task, a.token, a.commit, a.summary)
        print(f"Task {a.task}: {r['verdict']}")
        _checks(r)
        if r["verdict"] == "rejected":
            print(f"  attempts left: {r['attempts_left']}")
            return 2
    elif a.cmd == "release":
        b.release(a.task, a.token)
        print(f"Task {a.task} is open again.")
    elif a.cmd == "cancel":
        b.cancel(a.task)
        print(f"Task {a.task} is cancelled.")
    elif a.cmd == "receipts":
        for r in b.receipts(a.task):
            print(json.dumps(r, ensure_ascii=False))
    elif a.cmd == "recheck":
        r = b.recheck(a.task)
        print(f"Task {a.task}: the receipt says {r['receipt']}, the checks now say {r['now']}.")
        _checks(r)
        return 0 if r["agrees"] else 2
    elif a.cmd == "stats":
        print(f"{'WORKER':<24} {'SAID DONE':>9} {'WAS DONE':>9} {'TASKS':>6} {'FIRST TIME':>10} {'TOUCHED PROTECTED':>18}")
        for w in b.stats():
            print(f"{w['worker']:<24} {w['said_done']:>9} {w['was_done']:>9} {w['tasks']:>6} {w['done_first_time']:>10} {w['touched_protected']:>18}")
    elif a.cmd == "serve":
        from .mcp_server import build

        build(a.repo, a.owner).run()
    return 0
