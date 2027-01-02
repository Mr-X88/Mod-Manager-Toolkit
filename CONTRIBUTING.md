# Contributing

Bug reports and improvement suggestions are welcome through the repository's GitHub Issues.

For code changes:

1. Fork the repository and create a topic branch.
2. Keep changes focused and include regression tests for behavior changes.
3. Run all tests with `python .\tests\run_all_tests.py` on Windows (needs `python -m pip install pytest`).
4. Describe the change in [CHANGELOG.md](CHANGELOG.md).
5. Build the program with `python build.py standalone` where possible. The build tests the finished `.exe` itself.
6. Preserve the GPL license and the attribution/modified-version notice.

For changes distributed from a fork, follow [FORKING.md](FORKING.md).
