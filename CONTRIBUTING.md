# Contributing

We welcome reproducible bug reports, feature proposals, and pull requests for the public Core edition. Do not submit client assets, secrets, personal data, private logs or third-party material without appropriate rights.

1. Describe the issue or proposed improvement, with a minimal synthetic example when possible.
2. Create a focused branch, preserve backward compatibility where reasonable, and add regression tests.
3. Run `python -B -m unittest discover -s tests -v` and report observed results, including skips.
4. Keep new commands local, bounded and free of arbitrary shell execution. Use temporary directories and avoid overwriting existing output.
5. Open a pull request with the rationale, tests, and any new dependencies or licenses.

Do not post sensitive security findings publicly. Request a private reporting channel from the maintainer without sharing sensitive details in the public issue. Contributors must have the right to submit material under the repository license.
