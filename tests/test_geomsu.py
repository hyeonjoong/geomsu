import asyncio
import json
import sqlite3
import subprocess
import sys
import threading
import time

import pytest

from geomsu import Board, BoardError, ContractError
from geomsu import contract as ct
from geomsu.cli import main
from geomsu.inspect import _match

PY = f'"{sys.executable}"'
OLD = f"{PY} tests/old.py"
NEW = f"{PY} tests/new.py"


def git(repo, *a):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com", *a], check=True, capture_output=True, text=True).stdout.strip()


def commit(repo, message="work", **files):
    for name, text in files.items():
        p = repo / name.replace("__", "/").replace("_py", ".py")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", message, "--allow-empty")
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    commit(r, "start", money_py="def parse(s):\n    return int(s)\n",
           tests__old_py="import sys; sys.path.insert(0, '.')\nimport money\nassert money.parse('3') == 3\n",
           tests__new_py="import sys; sys.path.insert(0, '.')\nimport money\ntry:\n    money.parse('-3')\nexcept ValueError:\n    sys.exit(0)\nsys.exit(1)\n")
    return r


GOOD = "def parse(s):\n    n = int(s)\n    if n < 0:\n        raise ValueError(s)\n    return n\n"


def contract(**k):
    return ct.normalize({"title": "Reject negatives", "protect": ["tests/"], "check": [
        {"name": "negatives", "run": NEW}, {"name": "old", "run": OLD, "before": "passes"}]} | k)


def test_accepts_real_work(repo):
    b = Board(repo)
    t = b.post(contract())
    c = b.claim(t["id"], "ann")
    r = b.submit(1, c["token"], commit(repo, money_py=GOOD), "done")
    assert r["verdict"] == "accepted"
    assert b.show(1)["state"] == "accepted"
    assert b.stats() == [{"worker": "ann", "said_done": 1, "was_done": 1, "tasks": 1, "done_first_time": 1, "touched_protected": 0}]
    assert b.recheck(1)["agrees"]


def test_editing_the_tests_does_not_help(repo):
    b = Board(repo)
    b.post(contract())
    k = b.claim(1, "cheat")["token"]
    r = b.submit(1, k, commit(repo, tests__new_py="", tests__extra_py="x = 1\n"))
    assert r["verdict"] == "rejected" and r["attempts_left"] == 4
    assert r["protected_files_changed"] == ["tests/extra.py", "tests/new.py"]


def test_deleting_the_tests_does_not_help(repo):
    b = Board(repo)
    b.post(contract())
    k = b.claim(1, "w")["token"]
    git(repo, "rm", "-rq", "tests")
    r = b.submit(1, k, commit(repo, money_py=GOOD))
    assert r["verdict"] == "accepted" and len(r["protected_files_changed"]) == 2


def test_uncommitted_and_ignored_files_are_not_seen(repo):
    commit(repo, _gitignore="")
    b = Board(repo)
    b.post(contract(check=[{"name": "file", "run": f"{PY} -c \"open('out.txt')\""}]))
    k = b.claim(1, "w")["token"]
    sha = commit(repo, money_py=GOOD)
    (repo / "out.txt").write_text("only on my machine")
    assert b.submit(1, k, sha)["verdict"] == "rejected"


@pytest.mark.parametrize("checks, words", [
    ([{"name": "always", "run": f"{PY} -c pass"}], "already passes"),
    ([{"name": "new", "run": NEW}, {"name": "old", "run": NEW, "before": "passes"}], "should pass on the starting commit"),
])
def test_contract_that_cannot_tell_is_refused(repo, checks, words):
    b = Board(repo)
    with pytest.raises(BoardError, match=words):
        b.post(contract(check=checks))
    assert b.tasks() == []


@pytest.mark.skipif(sys.platform == "win32", reason="exit code 127")
def test_missing_command_is_not_a_failing_check(repo):
    with pytest.raises(BoardError, match="cannot run"):
        Board(repo).post(contract(check=[{"name": "typo", "run": "pytset -q"}]))


def test_hidden_checks_stay_hidden(repo, tmp_path):
    hidden = tmp_path / "hidden"
    hidden.mkdir()
    (hidden / "secret.py").write_text("import money, sys\ntry:\n    money.parse('-999')\nexcept ValueError:\n    sys.exit(0)\nprint('leak: tried -999')\nsys.exit(1)\n")
    f = tmp_path / "c.toml"
    f.write_text(f"title = 'Reject negatives'\nattach = 'hidden'\n[[check]]\nname = 'shown'\nrun = '''{NEW}'''\n"
                 f"[[check]]\nname = 'covert name'\nrun = '''{PY} secret.py'''\nhidden = true\n", encoding="utf-8")
    b = Board(repo)
    b.post(ct.load(f))
    (hidden / "secret.py").write_text("")  # editing the file later changes nothing
    k = b.claim(1, "w")["token"]
    hack = "def parse(s):\n    if s == '-3':\n        raise ValueError\n    return int(s)\n"
    r = b.submit(1, k, commit(repo, money_py=hack))
    assert r["verdict"] == "rejected" and r["hidden_checks"] == {"passed": 0, "of": 1} and [c["passed"] for c in r["checks"]] == [True]
    seen = json.dumps([b.show(1), r, b.tasks()])
    assert "covert" not in seen and "secret" not in seen and "leak" not in seen
    assert "leak" in json.dumps(b.receipts(1))
    assert b.submit(1, k, commit(repo, money_py=GOOD))["verdict"] == "accepted"


def test_each_check_starts_clean(repo):
    """The first check writes a file. The second must not find it."""
    b = Board(repo)
    b.post(contract(check=[{"name": "a", "run": f"{PY} -c \"open('left', 'w'); import money; money.X\""},
                           {"name": "b", "run": f"{PY} -c \"open('left')\""}]))
    r = b.submit(1, b.claim(1, "w")["token"], commit(repo, money_py=GOOD + "X = 1\n"))
    assert [c["passed"] for c in r["checks"]] == [True, False]


def test_claims_are_exclusive_and_expire(repo):
    b = Board(repo)
    b.post(contract())
    got = []

    def go(i):
        try:
            got.append(Board(repo).claim(1, f"w{i}")["token"])
        except BoardError as e:
            assert "taken by" in str(e)

    ts = [threading.Thread(target=go, args=(i,)) for i in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(got) == 1
    with pytest.raises(BoardError, match="does not hold"):
        b.submit(1, "guess", "HEAD")
    with sqlite3.connect(b.file) as db:
        db.execute("update task set lease = ?", (time.time() - 1,))
    db.close()
    new = b.claim(1, "next")["token"]
    with pytest.raises(BoardError, match="does not hold"):
        b.release(1, got[0])
    b.release(1, new)
    assert b.show(1)["state"] == "open"


def test_a_crash_during_inspection_does_not_lock_the_task(repo):
    b = Board(repo)
    b.post(contract())
    b.claim(1, "w")
    with sqlite3.connect(b.file) as db:
        db.execute("update task set state = 'inspecting', lease = ?", (time.time() + 60,))
    with pytest.raises(BoardError, match="inspecting"):
        b.claim(1, "x")
    with sqlite3.connect(b.file) as db:
        db.execute("update task set lease = ?", (time.time() - 1,))
    db.close()
    assert b.claim(1, "x")["state"] == "claimed"


def test_attempts_run_out(repo):
    b = Board(repo)
    b.post(contract(attempts=2))
    k = b.claim(1, "w")["token"]
    for i in range(2):
        r = b.submit(1, k, commit(repo, money_py=f"def parse(s):\n    return int(s)  # try {i}\n"))
    assert r["attempts_left"] == 0 and b.show(1)["state"] == "failed"
    with pytest.raises(BoardError):
        b.submit(1, k, "HEAD")


def test_empty_and_unrelated_commits_are_refused_without_using_an_attempt(repo):
    b = Board(repo)
    b.post(contract())
    k = b.claim(1, "w")["token"]
    with pytest.raises(BoardError, match="changes nothing"):
        b.submit(1, k, commit(repo))
    with pytest.raises(BoardError, match="no commit"):
        b.submit(1, k, "nonsense")
    git(repo, "checkout", "-q", "--orphan", "other")
    with pytest.raises(BoardError, match="build on"):
        b.submit(1, k, commit(repo, money_py=GOOD))
    assert b.show(1)["attempts_left"] == 5


def test_hanging_and_flaky_checks(repo):
    b = Board(repo)
    flaky = "import os,sys,money; money.X; n=len(os.listdir('.')); open(f'f{n}','w'); sys.exit(n % 2)"
    b.post(contract(check=[
        {"name": "hang", "run": f"{PY} -c \"import money, time; money.X; time.sleep(60)\"", "timeout": 2},
        {"name": "flaky", "run": f'{PY} -c "{flaky}"', "repeat": 4}]))
    k = b.claim(1, "w")["token"]
    sha = commit(repo, money_py=GOOD + "X = 1\n")
    t = time.monotonic()
    hang, flake = b.submit(1, k, sha)["checks"]
    assert time.monotonic() - t < 30
    assert not hang["passed"] and "stopped after 2 s" in hang["note"]
    assert not flake["passed"] and flake["note"] == "passed 2 of 4 runs"


def test_secrets_in_the_environment_are_not_passed_on(repo, monkeypatch):
    monkeypatch.setenv("MY_TOKEN", "hunter2")
    b = Board(repo)
    show = f"{PY} -c \"import os, money; print(os.environ.get('MY_TOKEN')); money.X\""
    b.post(contract(check=[{"name": "env", "run": show}]))
    b.post(contract(check=[{"name": "env", "run": show}], env=["MY_TOKEN"]))
    sha = commit(repo, money_py=GOOD + "X = 1\n")
    assert b.submit(1, b.claim(1, "w")["token"], sha)["checks"][0]["output"] == "None"
    assert b.submit(2, b.claim(2, "w")["token"], sha)["checks"][0]["output"] == "hunter2"


def test_altered_receipts_and_contracts_are_noticed(repo):
    b = Board(repo)
    b.post(contract())
    b.submit(1, b.claim(1, "w")["token"], commit(repo, money_py="def parse(s):\n    return 0\n"))
    with sqlite3.connect(b.file) as db:
        db.execute("update task set contract = replace(contract, 'negatives', 'positives')")
    db.close()
    with pytest.raises(BoardError, match="contract of task 1"):
        b.receipts()
    with sqlite3.connect(b.file) as db:
        db.execute("update receipt set body = replace(body, 'rejected', 'accepted')")
    db.close()
    with pytest.raises(BoardError, match="Receipt 1"):
        b.receipts()


def test_worktrees_share_one_board(repo, tmp_path):
    Board(repo).post(contract())
    git(repo, "worktree", "add", "-q", "-b", "mine", str(tmp_path / "wt"))
    b = Board(tmp_path / "wt")
    k = b.claim(1, "w")["token"]
    assert b.submit(1, k, commit(tmp_path / "wt", money_py=GOOD))["verdict"] == "accepted"
    assert Board(repo).show(1)["state"] == "accepted"


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks")
def test_planted_link_cannot_redirect_attached_files(repo, tmp_path):
    (tmp_path / "h" / "tests").mkdir(parents=True)
    (tmp_path / "h" / "tests" / "hid.py").write_text("import sys; sys.path.insert(0,'.'); import money; money.X")
    c = contract(check=[{"name": "h", "run": f"{PY} tests/hid.py"}], protect=[])
    c["attach"] = ct._attach(tmp_path / "h")
    b = Board(repo)
    b.post(c)
    k = b.claim(1, "w")["token"]
    outside = tmp_path / "outside"
    outside.mkdir()
    git(repo, "rm", "-rq", "tests")
    (repo / "tests").symlink_to(outside)
    assert b.submit(1, k, commit(repo, money_py=GOOD + "X=1\n"))["verdict"] == "accepted"
    assert list(outside.iterdir()) == []


@pytest.mark.parametrize("raw, words", [
    ({}, "title"), ({"title": "Do a thing"}, "at least one"), ({"title": "Do a thing", "bogus": 1}, "Unknown"),
    ({"title": "Do a thing", "check": [{"name": "aa", "run": "x", "before": "passes"}]}, "doing nothing"),
    ({"title": "Do a thing", "check": [{"name": "aa", "run": "x"}, {"name": "aa", "run": "y"}]}, "own name"),
    ({"title": "Do a thing", "check": [{"name": "aa", "run": "x", "timeout": True}]}, "whole number"),
])
def test_bad_contracts(raw, words):
    with pytest.raises(ContractError, match=words):
        ct.normalize(raw)


@pytest.mark.parametrize("name, pattern, hit", [
    ("tests/a/b.py", "tests/", True), ("tests/a.py", "tests", True), ("mytests/a.py", "tests", False), ("a/conftest.py", "**/conftest.py", True),
    ("conftest.py", "**/conftest.py", True), ("src/a.py", "src/*.py", True), ("src/x/a.py", "src/*.py", False), ("a+b.txt", "a+b.txt", True)])
def test_patterns(name, pattern, hit):
    assert _match(name, pattern) is hit


def test_not_a_repository(tmp_path):
    with pytest.raises(BoardError, match="git repository"):
        Board(tmp_path)


def test_cli(repo, tmp_path, capsys):
    f = tmp_path / "c.toml"
    f.write_text(f"title = 'Reject negatives'\nprotect = ['tests/']\n[[check]]\nname = 'new'\nrun = '''{NEW}'''\n", encoding="utf-8")
    R = ["--repo", str(repo)]
    assert main([*R, "post", str(f)]) == main([*R, "claim", "1", "--as", "ann"]) == 0
    token = capsys.readouterr().out.split("Token: ")[1].strip()
    bad = commit(repo, money_py="def parse(s):\n    return 1\n")
    assert main([*R, "submit", "1", bad, "--token", token]) == 2
    assert main([*R, "submit", "1", commit(repo, money_py=GOOD), "--token", token]) == 0
    for c in (["list"], ["show", "1"], ["receipts"], ["recheck", "1"], ["stats"], ["example"]):
        assert main([*R, *c]) == 0
    assert "attempts left: 4" in capsys.readouterr().out
    assert main([*R, "claim", "1", "--as", "x"]) == 1
    ct.normalize(__import__("tomllib").loads(__import__("geomsu.cli", fromlist=["x"]).EXAMPLE))


def test_mcp(repo):
    pytest.importorskip("mcp")
    from mcp import Client, StdioServerParameters

    async def go():
        async with Client(StdioServerParameters(command=sys.executable, args=["-m", "geomsu", "--repo", str(repo), "serve", "--owner"])) as c:
            async def call(name, **a):
                return (await c.call_tool(name, a)).structured_content

            t = await call("post_task", contract={"title": "Reject negatives", "check": [{"name": "new", "run": NEW}]})
            assert t["state"] == "open"
            assert "already passes" in (await call("post_task", contract={"title": "Nothing", "check": [{"name": "old", "run": OLD}]}))["refused"]
            assert "does not work over MCP" in (await call("post_task", contract={"title": "With files", "attach": "x", "check": [{"name": "new", "run": NEW}]}))["refused"]
            k = (await call("claim_task", task=1, worker="agent"))["token"]
            assert (await call("submit_work", task=1, token=k, commit=commit(repo, money_py=GOOD)))["verdict"] == "accepted"
            assert len((await call("read_receipts", task=1))["receipts"]) == 1

    asyncio.run(go())

    async def worker():
        from geomsu.mcp_server import build
        async with Client(build(repo)) as c:
            assert {t.name for t in (await c.list_tools()).tools} == {"list_tasks", "read_task", "claim_task", "submit_work", "release_task"}

    asyncio.run(worker())


def test_an_editable_install_is_not_tested_in_place_of_the_commit(repo, tmp_path, monkeypatch):
    """What "pip install -e" does, in short: the working folder is on the path of every Python."""
    (repo / "src" / "pkg").mkdir(parents=True, exist_ok=True)
    (repo / "src" / "pkg" / "__init__.py").write_text("x = 1\n", encoding="utf-8")
    commit(repo)
    site = tmp_path / "site"
    site.mkdir()
    (site / "sitecustomize.py").write_text(f"import sys\nsys.path.append({str(repo / 'src')!r})\n", encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(site))
    b = Board(repo)
    b.post(contract(env=["PYTHONPATH"], check=[{"name": "two", "run": f"{PY} -c \"import pkg; print(pkg.x); assert pkg.x == 2\""}]))
    k = b.claim(1, "w")["token"]
    (repo / "src" / "pkg" / "__init__.py").write_text("x = 7\n", encoding="utf-8")
    wrong = commit(repo)
    (repo / "src" / "pkg" / "__init__.py").write_text("x = 2\n", encoding="utf-8")  # right, but not committed
    r = b.submit(1, k, wrong)
    assert r["verdict"] == "rejected" and "7" in r["checks"][0]["output"].splitlines()
    right = commit(repo)
    (repo / "src" / "pkg" / "__init__.py").write_text("x = 9\n", encoding="utf-8")
    assert b.submit(1, k, right)["verdict"] == "accepted"


def test_protected_folder_in_other_letter_case(repo):
    """On macOS and Windows, Tests/new.py and Tests/more.py are written into tests/."""
    if git(repo, "config", "--type=bool", "--default", "false", "core.ignorecase") != "true":
        pytest.skip("this disk tells upper and lower case apart")
    b = Board(repo)
    look = f"{PY} -c \"import os, sys; sys.exit('more.py' not in os.listdir('tests'))\""
    b.post(contract(check=[{"name": "alone", "run": look}, {"name": "old", "run": OLD, "before": "passes"}]))
    k = b.claim(1, "w")["token"]
    empty = subprocess.run(["git", "-C", str(repo), "hash-object", "-w", "--stdin"], input="", capture_output=True, text=True, check=True).stdout.strip()
    for name in ("Tests/more.py", "Tests/old.py"):
        git(repo, "-c", "core.ignorecase=false", "update-index", "--add", "--cacheinfo", f"100644,{empty},{name}")
    git(repo, "commit", "-qm", "sneaky")
    r = b.submit(1, k, "HEAD")
    assert r["protected_files_changed"] == ["Tests/more.py", "Tests/old.py"]
    assert [c["passed"] for c in r["checks"]] == [False, True]


def test_protected_file_turned_into_a_folder(repo):
    b = Board(repo)
    b.post(contract(protect=["tests/new.py"]))
    k = b.claim(1, "w")["token"]
    (repo / "tests" / "new.py").unlink()
    (repo / "tests" / "new.py").mkdir()
    (repo / "tests" / "new.py" / "a.txt").write_text("x", encoding="utf-8")
    r = b.submit(1, k, commit(repo, money_py=GOOD))
    assert r["verdict"] == "accepted" and r["protected_files_changed"] == ["tests/new.py", "tests/new.py/a.txt"]


def test_endless_output_is_stopped_before_it_fills_the_disk(tmp_path, monkeypatch):
    import os

    from geomsu import inspect as desk

    monkeypatch.setattr(desk, "MAX_OUTPUT", 1_000_000)
    r = desk.execute(f"{PY} -c \"while True: print('x' * 1000)\"", tmp_path, dict(os.environ), 60)
    assert r["exit"] is None and r["note"] == "stopped after printing more than 1 MB" and r["seconds"] < 30


def test_post_says_why_the_new_check_fails(repo, tmp_path, capsys):
    f = tmp_path / "c.toml"
    f.write_text(f"title = 'Forgotten test'\nprotect = ['tests/']\n[[check]]\nname = 'new'\nrun = '''{PY} tests/forgotten.py'''\n", encoding="utf-8-sig")
    assert main(["--repo", str(repo), "post", str(f)]) == 0
    out = capsys.readouterr().out
    assert "forgot to commit" in out and "No such file or directory" in out


def test_attach_must_be_a_path(tmp_path):
    f = tmp_path / "c.toml"
    f.write_text("title = 'Do a thing'\nattach = 5\n[[check]]\nname = 'a'\nrun = 'x'\n", encoding="utf-8")
    with pytest.raises(ContractError, match="path of a folder"):
        ct.load(f)
