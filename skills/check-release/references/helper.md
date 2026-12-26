# The `blast-radius` command

How to describe a comparison, and how to read what comes back.

## Describe a comparison

```json
{
  "library": {"name": "werkzeug", "old": "2.3.7", "new": "3.0.0"},
  "python": "3.11",
  "dependent": {
    "name": "flask-login",
    "source": {"pypi": "Flask-Login", "version": "0.6.2"},
    "extra_requirements": ["pytest", "blinker", "asgiref", "semantic-version", "flask"],
    "test_command": ["python", "-m", "pytest", "-W", "default"]
  }
}
```

| Field | Meaning |
|---|---|
| `library.old`, `library.new` | A PyPI version, or `{"path": ...}` for a local directory, wheel or sdist such as an unreleased build |
| `python` | Default `3.12` |
| `exclude_newer` | Ignore packages published after this time. Defaults to just after the later of the two releases, or now for local builds |
| `dependent.source` | `{"pypi", "version"}`, `{"github": "owner/repo", "commit": "<full hash>"}` or `{"path"}` for a folder or source archive |
| `dependent.extras`, `groups`, `requirements_files`, `extra_requirements` | Where its test dependencies come from |
| `dependent.install` | `editable` (default) or `regular` |
| `dependent.test_command` | Default `["python", "-m", "pytest"]` |
| `dependent.env` | Extra environment variables. GitHub archives have no git history, so a project that reads its version from git may need `SETUPTOOLS_SCM_PRETEND_VERSION_FOR_<NAME>` here, with its name in capitals and `_` for `-`. Without `_FOR_<NAME>` it would also change the version of anything else built from source, such as the library |
| `limits` | `prepare_seconds`, `test_seconds`, `memory_mb`, `cpus`, `pids`, `min_free_disk_mb` |

Paths are relative to the spec file.

## Labels

| Label | Meaning |
|---|---|
| `broke` | At least one test passed in every old run and failed in every new one, or the whole suite stopped working |
| `flaky` | Nothing broke, but results changed between runs of the same version |
| `already_failing` | Nothing new failed. Some tests fail on both versions, and others pass on both |
| `could_not_test` | There was no fair comparison. `reason` says why, for example `version_limits` (the new version is ruled out), `no_passing_tests`, or `tests_missing_on_new` (more tests stopped running than still pass) |
| `unaffected` | Everything that passed on the old version and ran on the new one still passes |

A project gets the first label that fits, in roughly that order, so one that
broke can also have flaky tests or old failures. `verdict.json` lists each kind
separately. Its `baseline` field says whether the old side was `clean`,
`partial`, `none` or `unknown`.

If the two sides disagree, `run` repeats only the tests that disagree, on both
sides, until each has run `--confirm` times (default 5). A test that fails at
random half the time has about a 1 in 1,000 chance of looking like a break after
five runs, and 1 in 64 after three.

A test can also depend on the ones that ran before it. If no break repeats and
some test behaves steadily on its own but not as it did in the whole suite, the
whole suite is repeated instead, and its results decide. That also happens if
the repeats cannot run, if a whole suite stops working on the new version, or if
the test command is not pytest. When another break is already confirmed, such
tests are listed as `unconfirmed` and the whole suite is not repeated for them.

Tests that agree the first time are not repeated, so the `flaky` list in a
verdict covers only tests that disagreed or were run more than once.

Tests that passed before and did not run on the new version are listed under
`tests.not_compared`, whatever the label.

`blast-radius label results/<run id>` labels saved results again without
running anything.

## Read the results

```
results/<run id>/
  verdict.json             the label, the reason, and the tests behind it
  result.json              inputs, status of each step, test counts, every package that differed
  old/  new/
    prepare.log            resolving and installing
    lock.txt  freeze.txt   what was asked for, and what was installed
    runs/<n>/
      output.log  junit.xml
      tests.json           one entry per test: id, outcome, seconds, message
    rechecks/<n>/          the same files, for only the tests that disagreed
```

`prepare.status` is `ok`, `source_failed`, `resolve_conflict` (version limits
rule this combination out), `resolve_failed`, `install_failed`, or `skipped`
(the old side could not be prepared). A run's `status` is `completed` or
`no_report` (it finished without a usable pytest report). Either can also be
`timeout`, `killed` (usually out of memory) or `disk_limit`. A run that
completed can still have failing tests. If the tests finished but never exited,
the run is stopped 30 seconds after its report is written and marked
`"lingered": true`, with no exit code.

`runs` always covers the whole suite. If tests were repeated, `result.json` names
them in `rechecked` and each side has a `rechecks` list in the same form as
`runs`. In `verdict.json`, `rechecks` counts them, and a test that broke only as
part of the whole suite has `"only_in_full_suite": true`.

## Compare behavior that tests do not cover

```sh
blast-radius script spec.json try.py
```

This installs both sides in the same way, runs your Python script five times on
each, with no network, and compares what it printed, its exit code, and any files
it wrote to `/out/files/`:

| Answer | Meaning |
|---|---|
| `SAME` | Both versions gave the same output every time. Memory addresses such as `at 0x7f01` are ignored |
| `DIFFERENT` | Each version was consistent, and they disagree, or the script never finished on the new one. The difference is shown |
| `UNSTEADY` | The output changes between runs of one version, so print less |
| `COULDN'T COMPARE` | The script fails or does not finish on the old version, gave nothing to compare, or gave more than could be read back |
| `COULDN'T RUN` | A side could not be installed |

What goes to standard error, such as a deprecation warning, is shown if it
differs but does not change the answer. Files that change between runs of one
version, such as a PDF with a time in it, are named and not compared.

Each run is saved in `<side>/script/<n>/` as `stdout.log`, `stderr.log` and
`files/`. A run can print up to 16 MB and keep up to 200 files, at most 64 MB each
and 128 MB in total. Names may hold ASCII letters, digits, spaces and `._+-`. Any
other file is named as not compared, and then the answer is never `SAME`.

Files are saved under numbers, such as `001.png` or `002.data`, because tools can
run or obey a file by its name, such as `conftest.py` or `CLAUDE.md`. `files` in
`result.json` gives the real names. Do not rename them back or run them. A
`script` run has no `verdict.json`.

## Find projects to test

`blast-radius dependents NAME` reads the requirements of the 5,000 most downloaded
packages on PyPI and prints those that name the library: rank, latest version, and
the requirement. `--top 15000` reads all that the
[download list](https://hugovk.dev/top-pypi-packages/) has. It cannot see
applications that are only on GitHub, or packages that need the library only
through another one.

## Clean up

A run removes its containers when it ends or is stopped. If it was killed
outright, its container normally stops by itself one minute after its time limit, though
hostile code can prevent that.
`blast-radius clean` removes it at once, along with volumes, networks and
temporary folders, and leaves runs that are still going alone.

## Confirm a cause

Undo one change in a copy of the new version's source, and give that copy as
`library.new`:

```json
"library": {"name": "werkzeug", "old": "2.3.7", "new": {"path": "werkzeug-patched"}}
```

If the break goes away, that change caused it. Set `exclude_newer` to the value
in the first run's `result.json`, so that every other package stays the same.
