# Changelog

## 0.1.1 (2026-12-30)

- Wrong verdicts: if your project was installed with `pip install -e`, Python checks imported your working folder and not the submitted commit. A wrong commit could be accepted and a right one rejected. Checks now import from the copy. Run `geomsu recheck` on tasks accepted with 0.1.0 if this applies to you.
- On macOS and Windows, a commit could add files to a protected folder by writing its name in other letter case (`Tests/` for `tests/`).
- A check that printed without end could fill the disk before its time limit. It is now stopped after 100 MB.
- The contract in the README could not be posted once its new test was committed, and could not be fulfilled if it was not. It is corrected, and `post` now shows why each new check fails.
- `post_task` over MCP dropped `attach` without a word. It now refuses.
- Turning a protected file into a folder, or an `attach` that is not a path, ended in a traceback. Contracts saved with a byte order mark can be read.

## 0.1.0 (2026-12-30)

First release: contracts checked on the starting commit, exclusive claims that expire, inspection in fresh copies, protected files, hidden checks, repeated checks, chained receipts, worker statistics and an MCP server.
