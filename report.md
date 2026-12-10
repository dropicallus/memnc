# Test report: hello_pi

- Command: `python -m pytest test_hello_pi.py -q` (run from the repository root)
- Exit status: 0
- Summary: `4 passed, 1 warning in 0.02s`

The warning is an unrelated `PytestConfigWarning: Unknown config option: asyncio_mode`
from the project's pytest configuration (pytest-asyncio is not installed in this
environment). All 4 tests in `test_hello_pi.py` passed.

Note: the repository's `.venv` had dangling symlinks (broken interpreter), so pytest
was installed via `pip install pytest` into the system environment for this run.
