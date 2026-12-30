"""A contract says how finished work will be recognized, before anyone starts."""

from __future__ import annotations

import base64
import tomllib
from pathlib import Path, PurePosixPath

MAX_ATTACH = 5_000_000
FIELDS = {"title", "details", "base", "protect", "setup", "attach", "attempts", "lease_minutes", "env", "check"}
CHECK_FIELDS = {"name", "run", "before", "hidden", "timeout", "repeat"}


class ContractError(ValueError):
    """The contract cannot be used. The message says what to change."""


def load(path) -> dict:
    """Read a TOML contract. Attached files are stored inside it, so later edits do not matter."""
    path = Path(path)
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as e:
        raise ContractError(f"{path}: {e}") from e
    c = normalize(raw)
    if raw.get("attach"):
        if not isinstance(raw["attach"], str):
            raise ContractError("attach must be the path of a folder.")
        c["attach"] = _attach(path.parent / raw["attach"])
    return c


def _text(d: dict, key: str, least: int, where: str = "The contract") -> str:
    v = d.get(key)
    if not isinstance(v, str) or len(v.strip()) < least:
        raise ContractError(f"{where} needs {key}" + (f" (at least {least} characters)." if least > 1 else "."))
    return v.strip()


def _whole(d: dict, key: str, default: int, low: int, high: int) -> int:
    v = d.get(key, default)
    if type(v) is not int or not low <= v <= high:
        raise ContractError(f"{key} must be a whole number from {low} to {high}.")
    return v


def _strings(d: dict, key: str) -> list[str]:
    v = d.get(key, [])
    if not isinstance(v, list) or not all(isinstance(x, str) and x.strip() for x in v):
        raise ContractError(f"{key} must be a list of strings.")
    return v


def normalize(raw: dict) -> dict:
    extra = set(raw) - FIELDS
    if extra:
        raise ContractError(f"Unknown field: {', '.join(sorted(extra))}. A contract can have: {', '.join(sorted(FIELDS))}.")
    out = {
        "title": _text(raw, "title", 5),
        "details": str(raw.get("details", "")).strip(),
        "base": str(raw.get("base", "HEAD")),
        "protect": _strings(raw, "protect"),
        "setup": str(raw.get("setup", "")).strip(),
        "env": _strings(raw, "env"),
        "attempts": _whole(raw, "attempts", 5, 1, 100),
        "lease_minutes": _whole(raw, "lease_minutes", 120, 1, 10_080),
        "attach": {},
        "check": [],
    }
    checks = raw.get("check")
    if not isinstance(checks, list) or not checks:
        raise ContractError("The contract needs at least one [[check]].")
    for i, c in enumerate(checks, 1):
        where = f"Check {i}"
        if not isinstance(c, dict) or set(c) - CHECK_FIELDS:
            raise ContractError(f"{where} can have: {', '.join(sorted(CHECK_FIELDS))}.")
        before = c.get("before", "fails")
        if before not in ("fails", "passes"):
            raise ContractError(f'{where}: before must be "fails" (shows new work) or "passes" (guards what already works).')
        if not isinstance(c.get("hidden", False), bool):
            raise ContractError(f"{where}: hidden must be true or false.")
        out["check"].append({
            "name": _text(c, "name", 1, where), "run": _text(c, "run", 1, where), "before": before, "hidden": c.get("hidden", False),
            "timeout": _whole(c, "timeout", 300, 1, 7200), "repeat": _whole(c, "repeat", 1, 1, 50),
        })
    names = [c["name"] for c in out["check"]]
    if len(set(names)) != len(names):
        raise ContractError("Every check needs its own name.")
    if all(c["before"] == "passes" for c in out["check"]):
        raise ContractError('At least one check must have before = "fails". Otherwise doing nothing would be accepted.')
    return out


def _attach(folder: Path) -> dict[str, str]:
    if not folder.is_dir():
        raise ContractError(f"attach must be a folder: {folder}")
    files, total = {}, 0
    for f in sorted(folder.rglob("*")):
        if f.is_symlink() or not f.is_file() or "__pycache__" in f.parts:
            continue
        data = f.read_bytes()
        total += len(data)
        if total > MAX_ATTACH:
            raise ContractError("Attached files are limited to 5 MB in all.")
        files[PurePosixPath(f.relative_to(folder)).as_posix()] = base64.b64encode(data).decode()
    if not files:
        raise ContractError(f"attach is empty: {folder}")
    return files


def public(c: dict) -> dict:
    """What a worker may see. Hidden checks are only counted."""
    shown = [k for k in c["check"] if not k["hidden"]]
    return {
        "title": c["title"], "details": c["details"], "protect": c["protect"], "setup": c["setup"], "attempts": c["attempts"],
        "checks": [{k: x[k] for k in ("name", "run", "before", "timeout", "repeat")} for x in shown],
        "hidden_checks": len(c["check"]) - len(shown), "attached_files": len(c["attach"]),
    }
