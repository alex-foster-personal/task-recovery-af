# Notes for coding agents

- All the code is in `recovery.py`; tests are in `tests/test_recovery.py`. Run them
  from the repository root. `just test` and `just check` run tests, Ruff, mypy and
  CLI help.
- The only runtime dependency is psutil, pinned in the script header, `justfile`,
  `.github/workflows/ci.yml`, `README.md` and `_install`. Change all together.
- Never infer that a task is complete from silence, kill an existing owner, rewrite a
  transcript, or start a second supervisor while the registry lock is held. A process
  that cannot be inspected must block the launch.
- Do not run `install` or `uninstall` as a test: they change launchd on the machine.
- Never test against a real session that might be running.
