# Test report: hello_pi

## pytest run: test_hello_pi.py

```
$ python -m pytest test_hello_pi.py -q
/usr/local/lib/python3.12/site-packages/pytest_asyncio/plugin.py:306: PytestDeprecationWarning: The configuration option "asyncio_default_fixture_loop_scope" is unset.
The event loop scope for asynchronous fixtures will default to the fixture scope. Future versions of pytest-asyncio will default the loop scope for asynchronous fixtures to "function" scope. Set the default fixture loop scope explicitly in order to avoid unexpected behavior in the future. Valid fixture loop scopes are: "function", "class", "module", "package", "session". Set it to "fixture-scope" to keep the current behavior.

  warnings.warn(PytestDeprecationWarning(_DEFAULT_FIXTURE_LOOP_SCOPE_UNSET))
....                                                                     [100%]
4 passed in 0.01s
```

Result: **4 passed**, exit status 0.

Tests covered: `test_add_positive`, `test_add_negative`, `test_add_zero`, `test_add_floats`
(in `test_hello_pi.py`, importing `add` from `hello_pi.py`). Both files verified with
`python -m py_compile hello_pi.py test_hello_pi.py` (clean).

The single warning is an unrelated `PytestDeprecationWarning` from the project's
pytest-asyncio configuration; it does not affect the tests.
$ python -m pytest test_hello_pi.py -q
....                                                                     [100%]
4 passed in 0.01s
exit=0

## Latest verification run (in repository root)

```
$ python -m pytest test_hello_pi.py -q
....                                                                     [100%]
4 passed in 0.01s
exit=0
```
## pytest run

```
$ python -m pytest test_hello_pi.py -q
/usr/local/lib/python3.12/site-packages/pytest_asyncio/plugin.py:306: PytestDeprecationWarning: The configuration option "asyncio_default_fixture_loop_scope" is unset.
The event loop scope for asynchronous fixtures will default to the fixture scope. Future versions of pytest-asyncio will default the loop scope for asynchronous fixtures to "function" scope. Set the default fixture loop scope explicitly in order to avoid unexpected behavior in the future. Valid fixture loop scopes are: "function", "class", "module", "package", "session". Set it to "fixture-scope" to keep the current behavior.

  warnings.warn(PytestDeprecationWarning(_DEFAULT_FIXTURE_LOOP_SCOPE_UNSET))
.....                                                                    [100%]
5 passed in 0.01s
```

Exit status: 0


## Final verification run (repository root)

```
$ python -m pytest test_hello_pi.py -q
.....                                                                    [100%]
5 passed in 0.01s
```

Exit status: 0. Files on disk verified: `hello_pi.py`, `test_hello_pi.py`, `report.md`.

## Final verification (re-run)

```
$ python -m pytest test_hello_pi.py -q
/usr/local/lib/python3.12/site-packages/pytest_asyncio/plugin.py:306: PytestDeprecationWarning: The configuration option "asyncio_default_fixture_loop_scope" is unset.
The event loop scope for asynchronous fixtures will default to the fixture scope. Future versions of pytest-asyncio will default the loop scope for asynchronous fixtures to "function" scope. Set the default fixture loop scope explicitly in order to avoid unexpected behavior in the future. Valid fixture loop scopes are: "function", "class", "module", "package", "session". Set it to "fixture-scope" to keep the current behavior.

  warnings.warn(PytestDeprecationWarning(_DEFAULT_FIXTURE_LOOP_SCOPE_UNSET))
.....                                                                    [100%]
5 passed in 0.01s
```

Exit status: 0

## Revision-2 re-verification (fresh run, files confirmed on disk)

```
$ python -m pytest test_hello_pi.py -q
.....                                                                    [100%]
5 passed in 0.01s
```

Exit status: 0. Confirmed present via `ls`: hello_pi.py, test_hello_pi.py, report.md.

## Verification run (repository root /tmp/mtree-mtgqgsuc/mem-a9fe1c0faa, revision 3)

Files confirmed present via `ls` in the repository root before this run.

```
$ cd /tmp/mtree-mtgqgsuc/mem-a9fe1c0faa && python -m pytest test_hello_pi.py -q
.....                                                                    [100%]
5 passed in 0.01s
```

Exit status: 0. `python -m py_compile hello_pi.py test_hello_pi.py` clean.
Tests: test_add_positives, test_add_with_zero, test_add_negatives,
test_add_mixed_signs, test_add_floats (5 passed).
