"""The board as MCP tools. Workers can claim and submit. Only the owner can post."""

from __future__ import annotations

from typing import Any

from . import __version__
from . import contract as ct
from .board import Board, BoardError
from .inspect import GitError

GUIDE = """This is a task board with an inspection desk. Work is accepted when the desk's own checks pass, not when you say it is done.
1. list_tasks, then read_task. The contract is fixed: read every check before you start.
2. claim_task and keep the token.
3. Work on your own branch or worktree from the starting commit. Commit your work. Untracked and uncommitted files are never seen by the desk.
4. submit_work with the commit. The desk copies that commit into a fresh folder, puts protected files back to their original state and runs the checks.
If the work is rejected, read the output, fix the cause and submit again. Attempts are limited. Hidden checks report only how many passed.
Do not edit protected files; it has no effect and it is recorded. If you cannot finish, release_task."""


def build(repo, owner: bool = False):
    try:
        from mcp.server import MCPServer
    except ImportError as e:
        raise BoardError('MCP support is not installed. Run: pip install "geomsu[mcp]"') from e
    board = Board(repo)
    app = MCPServer("geomsu", instructions=GUIDE, version=__version__, log_level="WARNING")

    def safe(f, *a) -> dict[str, Any]:
        try:
            return f(*a)
        except (BoardError, ct.ContractError, GitError) as e:
            return {"refused": str(e)}

    @app.tool()
    def list_tasks() -> dict[str, Any]:
        """Every task with its state: open, claimed, inspecting, accepted, failed or cancelled."""
        return safe(lambda: {"tasks": board.tasks()})

    @app.tool()
    def read_task(task: int) -> dict[str, Any]:
        """The full contract of one task, as far as a worker may see it."""
        return safe(board.show, task)

    @app.tool()
    def claim_task(task: int, worker: str) -> dict[str, Any]:
        """Take an open task. Returns a token you need for submitting. The claim runs out after a while."""
        return safe(board.claim, task, worker)

    @app.tool()
    def submit_work(task: int, token: str, commit: str, summary: str = "") -> dict[str, Any]:
        """Hand in a commit for inspection. Uses one attempt. Can take as long as the checks take.
        Give the full hash (git rev-parse HEAD in your worktree). The word HEAD would mean the desk's own folder."""
        return safe(board.submit, task, token, commit, summary)

    @app.tool()
    def release_task(task: int, token: str) -> dict[str, Any]:
        """Give a task back so another worker can take it."""
        return safe(lambda: board.release(task, token) or {"released": task})

    if owner:
        @app.tool()
        def post_task(contract: dict[str, Any]) -> dict[str, Any]:
            """Post a task. The checks run on the starting commit first, and the post is refused if they cannot tell undone from done.
            Example: {"title": "Reject negative amounts", "protect": ["tests/"], "check": [{"name": "new test", "run": "pytest -q tests/test_neg.py"},
            {"name": "old tests", "run": "pytest -q", "before": "passes"}]}"""
            if contract.get("attach"):
                return {"refused": "attach does not work over MCP. Post this contract with: geomsu post FILE"}
            return safe(lambda: board.post(ct.normalize(contract), by="mcp"))

        @app.tool()
        def read_receipts(task: int) -> dict[str, Any]:
            """Full inspection receipts for one task, hidden checks included."""
            return safe(lambda: {"receipts": board.receipts(task)})

    return app
