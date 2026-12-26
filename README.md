# blast-radius

Test a Python release on the projects that use it.

It takes one library, an old and a new version, and
one project that depends on it. It runs the project's own tests against both
versions, changing nothing else, saves the raw results, and labels what it saw.

## Set up

You need Linux, Python 3.11+, Docker 28+, and
[gVisor](https://gvisor.dev/docs/user_guide/install/) registered with Docker
(`sudo runsc install`, then reload Docker). The runner refuses to start without
gVisor, because the projects it tests are strangers' code.

```sh
pip install -e .
blast-radius doctor   # runs hostile code in the sandbox and checks it stays there
blast-radius run examples/toy/breaks.json --repeats 2
blast-radius run examples/flask-login-werkzeug.json   # a real break from 2023
```

If your network inspects TLS, pass `--ca-bundle FILE` or set
`BLAST_RADIUS_CA_BUNDLE`.

## Describe a comparison

```json
{
  "library": {"name": "werkzeug", "old": "2.3.7", "new": "3.0.0"},
  "python": "3.11",
  "dependent": {
    "name": "flask-login",
    "source": {"pypi": "Flask-Login", "version": "0.6.2"},
    "extra_requirements": ["pytest"]
  }
}
```

| Field | Meaning |
|---|---|
| `library.old`, `library.new` | A PyPI version, or `{"path": ...}` for a local directory, wheel or sdist such as an unreleased build |
| `python` | Default `3.12` |
| `exclude_newer` | Ignore packages published after this time. Defaults to just after the later of the two releases, or now for local builds |
| `dependent.source` | `{"pypi", "version"}`, `{"github": "owner/repo", "commit": "<full hash>"}` or `{"path"}` |
| `dependent.extras`, `groups`, `requirements_files`, `extra_requirements` | Where its test dependencies come from |
| `dependent.install` | `editable` (default) or `regular` |
| `dependent.test_command` | Default `["python", "-m", "pytest"]` |
| `dependent.env` | Extra environment variables. GitHub archives have no git history, so a project that reads its version from git needs `SETUPTOOLS_SCM_PRETEND_VERSION` here |
| `limits` | `prepare_seconds`, `test_seconds`, `memory_mb`, `cpus`, `pids`, `min_free_disk_mb` |

Paths are relative to the spec file.

## Labels

| Label | Meaning |
|---|---|
| `broke` | At least one test passed in every old run and failed in every new one, or the whole suite stopped working |
| `flaky` | Nothing broke, but results changed between runs of the same version |
| `already_failing` | Nothing new failed. Some tests, or the whole suite, fail on both versions |
| `could_not_test` | There was no fair comparison. `reason` says why, for example `version_limits` when the new version is ruled out |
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

## Report on a release

```sh
blast-radius report results/ --out report/
```

This turns the saved results for one release into `report.md`, for its
maintainer, and `report.json`, with the same facts as data. Pass results
directories or a directory that contains them. If a project was tested more than
once, the latest run counts. No model is called.

Failures with the same cause are grouped across projects, using the error
message. The traceback then says where each one happened:

| Where | Meaning |
|---|---|
| Its own code | The project's code called the library, or raised the error |
| Through another package | A different package that uses the library failed, such as a mocking tool |
| Its tests | A test, doc or example used something the library no longer accepts |
| Can't tell | A test's own check failed, no traceback was saved, or the tests stopped before trying the project's code |

A project counts under its own code if any failure happened there. It counts as
failing only in its tests if that is true of every failure. Tracebacks come from
pytest, so other test commands always give "can't tell".

If the library's import name differs from its package name, pass `--module`.

Explanations can be written separately and added with `--explanations FILE`:

```json
{
  "release": "httpx 0.28.0",
  "written_by": "Claude",
  "ai": true,
  "explanations": {"argument-proxies": "Markdown text"}
}
```

The keys are the cause ids in `report.json`. The report names the author, says
if it is an AI, and rejects a file written for another release or an unknown
cause. The text is included as it is, so only use files you trust.

## How the two sides stay the same

- The old side is resolved first. The new side starts from those exact versions
  and changes one only if the new library requires it. Every difference is listed
  in `environment_changes`.
- Both use the same image, Python, paths, environment variables, limits and date cutoff.
- Each test run gets a fresh container and an untouched copy of the source.

## How strangers' code is contained

- All of it, including build steps, runs under gVisor as an unprivileged user
  with no capabilities and with limits on memory, processes and time.
- The host downloads archives but never unpacks or runs them.
- Tests have no network. Builds can reach only a read-only PyPI mirror that
  accepts `GET` for package pages and files. They get no tunnel to the outside.
- No host directory is mounted except a read-only one holding that run's inputs.
- Results are read from a size-capped stream, and links in it are ignored.

Known limits: tests that need the internet fail on both sides, builds that
download from anywhere but PyPI fail, and a malicious project could forge its
own test report. The disk limit is a floor on the machine's free space, not a
quota for each run.

## Develop

```sh
pip install -e . pytest
pytest                  # tests that need Docker and gVisor are skipped without them
```

## License

[MIT](LICENSE)
