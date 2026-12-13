# Contributing

Bug reports and improvement suggestions are welcome through the repository's GitHub Issues.

For code changes:

1. Fork the repository and create a topic branch.
2. Keep changes focused and include regression tests for behavior changes.
3. Run `python -m unittest discover -s tests -v` on Windows with Python 3.12.
4. Build and smoke-test the portable application with `build_windows.ps1` where possible.
5. Preserve the GPL license and the attribution/modified-version notice.

For changes distributed from a fork, follow [FORKING.md](FORKING.md).
