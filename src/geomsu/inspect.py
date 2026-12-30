"""Run a contract against one commit in a fresh copy of the repository."""

from __future__ import annotations

import base64
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

KEEP_ENV = ("PATH", "LANG", "LC_ALL", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP", "TMPDIR", "NUMBER_OF_PROCESSORS")
TAIL = 4000
MAX_OUTPUT = 100_000_000


class GitError(RuntimeError):
    pass


def git(repo, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, encoding="utf-8", errors="replace")
    if r.returncode:
        raise GitError(r.stderr.strip() or f"git {args[0]} failed")
    return r.stdout.strip()


def resolve(repo, rev: str) -> str:
    if rev.startswith("-"):
        raise GitError(f"Not a commit: {rev}")
    try:
        return git(repo, "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}")
    except GitError as e:
        raise GitError(f"There is no commit {rev} in this repository.") from e


def _writable(func, path, _exc):
    os.chmod(path, stat.S_IWRITE)
    func(path)


@contextmanager
def fresh_copy(repo, commit: str):
    """A clone that shares objects but nothing else: no untracked files, no hooks, no local settings."""
    top = Path(tempfile.mkdtemp(prefix="geomsu-"))
    try:
        work = top / "work"
        git(repo, "clone", "--quiet", "--shared", "--no-checkout", str(Path(repo).resolve()), str(work))
        git(work, "checkout", "--quiet", "--detach", commit)
        (top / "home").mkdir()
        yield work
    finally:
        shutil.rmtree(top, onexc=_writable) if sys.version_info >= (3, 12) else shutil.rmtree(top, onerror=_writable)


def _tracked(work, rev: str, patterns: list[str], fold: bool = False) -> set[str]:
    out = git(work, "-c", "core.quotepath=off", "ls-tree", "-r", "-z", "--name-only", rev)
    names = [n for n in out.split("\0") if n]
    if fold:
        return {n for n in names if any(_match(n.casefold(), p.casefold()) for p in patterns)}
    return {n for n in names if any(_match(n, p) for p in patterns)}


def _match(name: str, pattern: str) -> bool:
    """A path, a folder, or a glob where ** crosses folders and * does not."""
    import re

    p = pattern.removeprefix("./").rstrip("/")
    if name == p or name.startswith(p + "/"):
        return True
    rx = re.escape(p).replace(r"\*\*/", "(?:.*/)?").replace(r"\*\*", ".*").replace(r"\*", "[^/]*").replace(r"\?", "[^/]")
    return re.fullmatch(rx, name) is not None


def restore(work: Path, base: str, commit: str, patterns: list[str]) -> list[str]:
    """Put protected files back to how they were at the base. Returns the ones that had been changed."""
    if not patterns:
        return []
    # Where the disk ignores case (macOS, Windows), Tests/conftest.py lands in tests/ and must count as protected.
    fold = git(work, "config", "--type=bool", "--default", "false", "--get", "core.ignorecase") == "true"
    before, after = _tracked(work, base, patterns, fold), _tracked(work, commit, patterns, fold)
    changed = set(git(work, "-c", "core.quotepath=off", "diff", "--name-only", "--no-renames", "-z", base, commit).split("\0")) & (before | after)
    added = changed - before
    for name in added:
        if (work / name).is_symlink() or (work / name).is_file():
            (work / name).unlink()
    overwritten = {name.casefold() for name in added} if fold else set()
    for name in sorted(before):
        if name in changed or name.casefold() in overwritten:
            git(work, "checkout", "--quiet", base, "--", f":(literal){name}")
    return sorted(changed)


def _safe_join(work: Path, name: str) -> Path:
    """Follow no link that the submitted tree may have planted."""
    p = work
    parts = Path(name).parts
    if Path(name).is_absolute() or ".." in parts:
        raise GitError(f"Attached file leaves the copy: {name}")
    for part in parts:
        p = p / part
        if p.is_symlink():
            p.unlink()
    return p


def lay(work: Path, files: dict[str, str]) -> None:
    for name, data in files.items():
        p = _safe_join(work, name)
        p.parent.mkdir(parents=True, exist_ok=True)
        if p.is_dir():
            shutil.rmtree(p)
        p.write_bytes(base64.b64decode(data))


def environment(work: Path, allow: list[str]) -> dict[str, str]:
    env = {k: os.environ[k] for k in (*KEEP_ENV, *allow) if k in os.environ}
    home = str(work.parent / "home")
    # Without this, a project installed with "pip install -e" would be imported from its own folder and not from the copy.
    paths = [str(work)] + ([str(work / "src")] if any(work.glob("src/*/__init__.py")) else [])
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [*paths, env.get("PYTHONPATH")]))
    return env | {"HOME": home, "USERPROFILE": home, "CI": "1", "PYTHONDONTWRITEBYTECODE": "1", "GIT_TERMINAL_PROMPT": "0"}


def execute(command: str, work: Path, env: dict, timeout: int) -> dict:
    """Run one command and everything it starts, with a hard stop."""
    start = time.monotonic()
    group = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
    with tempfile.TemporaryFile() as out:
        p = subprocess.Popen(command, shell=True, cwd=work, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, **group)
        code = note = None
        try:
            while code is None and note is None:
                left = start + timeout - time.monotonic()
                try:
                    code = p.wait(max(0.0, min(0.2, left)))
                except subprocess.TimeoutExpired:
                    if os.fstat(out.fileno()).st_size > MAX_OUTPUT:
                        note = f"stopped after printing more than {MAX_OUTPUT // 1_000_000} MB"
                    elif left <= 0.2:
                        note = f"stopped after {timeout} s"
        finally:
            _stop(p)
        size = out.seek(0, os.SEEK_END)
        out.seek(max(0, size - TAIL))
        text = out.read().decode("utf-8", "replace").strip()
    return {"exit": code, "seconds": round(time.monotonic() - start, 2), "output": text, "note": note}


def _stop(p: subprocess.Popen) -> None:
    """Also end anything the command left running."""
    if os.name == "nt":
        if p.poll() is None:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True)
    else:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    p.wait()


def inspect(repo, contract: dict, base: str, commit: str) -> dict:
    """Every check gets its own fresh copy, so one check cannot prepare the ground for another."""
    results, tampered = [], []
    for c in contract["check"]:
        with fresh_copy(repo, commit) as work:
            tampered = restore(work, base, commit, contract["protect"])
            lay(work, contract["attach"])
            env = environment(work, contract["env"])
            if contract["setup"]:
                s = execute(contract["setup"], work, env, 1800)
                if s["exit"] != 0:
                    results.append({"name": c["name"], "passed": False, "runs": 0, "passes": 0, **s, "note": "setup failed"})
                    continue
            runs = [execute(c["run"], work, env, c["timeout"]) for _ in range(c["repeat"])]
        good = [r["exit"] == 0 for r in runs]
        shown = runs[good.index(False)] if False in good else runs[-1]
        r = {"name": c["name"], "passed": all(good), "runs": len(runs), "passes": sum(good), **shown}
        if any(good) and not all(good):
            r["note"] = f"passed {sum(good)} of {len(good)} runs"
        results.append(r)
    return {"checks": results, "protected_files_changed": tampered}
