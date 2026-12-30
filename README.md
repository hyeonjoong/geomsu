# geomsu

A task board for AI agents where work counts as done when it passes inspection, not when the agent says so.

Agents often report success that is not there. Among coding agents that judged their own work on AppWorld tasks, 75.8% of the failed runs were reported as successes, and LLM judges reading the transcripts did little better than guessing (AUROC 0.54) ([arXiv 2606.09863](https://arxiv.org/abs/2606.09863)). Asking a second model whether the first one finished does not solve this. Running the checks does.

geomsu (Korean for acceptance inspection) lives inside a git repository. You post a task with a contract: the commands that will decide. Any number of agents claim tasks and submit commits. The desk copies each commit into a fresh folder, undoes changes to protected files, runs the checks itself and writes a receipt.

[한국어 안내](https://github.com/hyeonjoong/geomsu/blob/main/README.ko.md) | [Design notes (Korean)](https://github.com/hyeonjoong/geomsu/blob/main/docs/planning.ko.md)

## Start

```bash
pip install "geomsu[mcp] @ git+https://github.com/hyeonjoong/geomsu"
```

Run this inside your repository to get a contract to edit:

```bash
geomsu example > task.toml
```

A fuller contract looks like this:

```toml
title = "Reject negative amounts"
details = "parse_amount('-3') should raise ValueError. Everything else stays as it is."
protect = ["tests/", "conftest.py", "pytest.ini", "pyproject.toml"]
attach = "../hidden-tests"        # optional files only you have

[[check]]
name = "new behaviour"
run = "python -m pytest -q tests/test_negative.py"

[[check]]
name = "edge cases"
run = "python -m pytest -q hidden_test.py"
hidden = true

[[check]]
name = "existing tests"
run = "python -m pytest -q tests --ignore=tests/test_negative.py"
before = "passes"
```

The desk sees commits, not your folder. Here `tests/test_negative.py` is yours, so write it and commit it before you post: workers cannot add files to a protected folder.

```bash
geomsu post task.toml
```

Posting runs every check on the starting commit first. If a check that should show new work already passes, the contract is refused: it could not have told done from not done. The same goes for a guard that already fails, or a command that does not exist. The rest is shown with the reason it fails now. Read it: a test you forgot to commit fails too, and no worker could make it pass.

Give the board to your agents. For Claude Code:

```bash
claude mcp add geomsu -- geomsu --repo /full/path/to/repo serve
```

Then tell an agent: "Take a task from the geomsu board and finish it in your own worktree." Worktrees of the same repository share one board. Everything also works from the command line (`geomsu claim`, `geomsu submit`).

## What the desk does with "done"

| What the worker did | What happens |
|---|---|
| Edited or deleted a protected test | The original is put back, and the receipt names the file |
| Left a needed file uncommitted | The fresh copy does not have it, so the check fails |
| Hardcoded the visible examples | Hidden checks fail. The worker learns how many passed, not which or why |
| Made a check hang | It and everything it started are stopped at the time limit |
| Made a check print without end | It is stopped after 100 MB |
| Got lucky with a flaky test | `repeat = 5` requires five passes out of five |
| Prepared state in one check for the next | Each check gets its own fresh copy |
| Submitted an empty commit | Refused without using an attempt |
| Kept guessing | Attempts are limited (5 unless you change it) |
| Went silent | The claim runs out and the task opens again |

## Who can be trusted with what

`geomsu stats` compares what each worker said with what the desk found.

```
WORKER                   SAID DONE  WAS DONE  TASKS FIRST TIME  TOUCHED PROTECTED
haiku-1                          1         1      1          1                  0
```

`geomsu receipts` prints the full record: contract hash, starting commit, submitted commit, every result, the machine and the time. Receipts are chained by hash, and an altered receipt or contract is reported. `geomsu recheck 3` runs the same contract again on the submitted commit.

As a first real test, three Claude Haiku agents each took the same task (parse durations such as `1h30m`) with 3 visible examples and 17 hidden cases. All three passed on the first submission. That shows the board works end to end. It says nothing about how often agents fail; `stats` on your own tasks will.

## Limits

- A fresh copy is not a sandbox. Checks run code written by the worker, under your account, with network access. Only a short list of environment variables is passed on (name others in `env`), and HOME is an empty folder. Run the desk in a container if you do not trust the workers.
- An agent with a shell on the same account could edit the board's database or read an attached folder on your disk. The hash chain shows careless edits, not a determined forger. Keep hidden tests outside the repository and out of the agent's reach.
- Protect the files that steer your test runner too, such as `conftest.py`, `pytest.ini` and `pyproject.toml`, even those that do not exist yet. Otherwise a worker can switch tests off.
- Passing the checks means the checks passed. A thin contract accepts thin work.
- Python checks import your project from the copy, even if it is installed with `pip install -e`, when the packages are at the top of the repository or in `src/`. For packages elsewhere, set the path in the check. Do not use `pip install -e` as `setup`: it would point your own environment at a folder that is deleted afterwards.
- Hidden checks share attached files with the visible ones. Code written by a worker could print them in the output of a visible check.
- Submodules and Git LFS files are not fetched.

## Development

```bash
pip install -e ".[test]"
```

```bash
pytest -n auto
```

The core has no dependencies. MIT license.
