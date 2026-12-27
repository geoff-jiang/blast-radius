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
| `dependent.folder` | The project's folder inside its source, such as `packages/name`, if the repository holds several. Only that folder is used |
| `dependent.extras`, `groups`, `requirements_files`, `extra_requirements` | Where its test dependencies come from |
| `dependent.install` | `editable` (default) or `regular` |
| `dependent.ignore_limits` | Default `false`. `true` installs both versions of the library even if this project, or something it depends on, does not allow them. It shows what will break once the limit is raised, not what users have today |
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

`needed_network` counts the tests that failed on both versions with a message that
shows they wanted the internet. A test can hide that, so there may be more.
`skipped` counts the tests that were skipped on the new version.
`limits_ignored` is true if the spec set `ignore_limits`.

Tests that passed before and did not run on the new version are listed under
`tests.not_compared`, whatever the label.

`blast-radius label results/<run id>` labels saved results again without
running anything.

## Check many projects at once

```sh
blast-radius batch plan/*-tests.json
```

This does what `run` does for each spec, several at a time, and prints one line as each
one finishes. By default it runs as many as fit if each uses all the memory and processors
that its limits allow, which is careful. `--workers N` sets the number. With too many, slow
tests can reach their time limit, so watch for `flaky` and `could_not_test`.

`batch-<time>.json` in the results folder has the label, time and results folder of every
project, how long each one waited, and projects per hour. A project that could not be
checked has an `error` instead of a label, and then the command ends with 2.

`--fresh` and `--telemetry` work as they do for `run`. With `--redis`, give `--telemetry` to
the workers, because they send the timings.

### Share the work between machines

This is optional, and needs Redis 6.2 or newer and `pip install 'blast-radius[redis]'`:

```sh
export BLAST_RADIUS_REDIS_URL=redis://:password@queue-host:6379/0    # on every machine
blast-radius worker --workers 4              # on each machine that runs checks
blast-radius batch plan/*-tests.json --redis # on one machine, to hand out the work and wait
```

- Each worker takes a check when it has room. If a worker dies, another one takes over
  its checks after a minute. A check that is taken three times without a result is given up.
- Stopping `batch` calls off what is left of it. Stopping a worker puts its checks back.
- Labels come back through Redis. Logs and test results stay in the results folder of the
  worker that ran the check, unless the workers share a folder.
- Keep that Redis private. Whoever can write to it can have your workers run code. The code
  runs in the sandbox, but a spec can also name files to copy into it. So workers refuse
  specs with a `path` unless they are started with `--local-paths`.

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

`prepare.cached` is `true` if the side was installed by an earlier run.

## Packages are installed once

`run` and `script` keep each installed side, and use it again when everything that
went into it is the same: the project's source, the library's version or build, the
rest of the spec that affects installing, the sandbox image and `exclude_newer`. Then
that side is ready in about a second. The tests always run again.

- A new project always installs, even if it needs the same packages as another. Each
  project's code can write to its own packages while it installs, so they are never shared.
- With a local build of the library, set `exclude_newer`. Without it the cutoff is
  now, which differs each time, so nothing is kept. With it, a new build
  reinstalls only its own side.
- `--fresh` installs both sides again, for example if an install went wrong in a way that
  still counted as `ok`.
- The 50 sides used last are kept, and fewer if that would leave too little free disk
  space. Set `BLAST_RADIUS_KEEP` to another number, or to `0` to keep none.
  `blast-radius clean --all` removes them.

## Compare behavior that tests do not cover

```sh
blast-radius script spec.json try.py
```

This installs both sides in the same way, runs your Python script five times on
each, with no network, in the project's folder (`/work/src`), and compares what it printed, its exit code, and any files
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

## Choose projects to test

```sh
blast-radius choose qrcode --old 8.2 --new 9.0rc3 --out plan
```

`--new` can also be the path of a wheel, a source archive or a folder. A wheel is best,
because it always says its version and what it requires. If the copy does not say its
version, or it will be released under another one, add `--new-version`, so that version
limits can be checked.

1. It compares the Python code of the two versions: what is gone, what takes other
   arguments, which defaults and which bodies changed. Comments, docstrings and
   layout do not count. It also lists requirements that changed. Compiled code cannot be
   compared. The output says so, and says if a local copy did not list its requirements.
2. It takes the packages that depend on the library among the 5,000 most
   downloaded ones on PyPI, or among 15,000 if that gives fewer than 20. `--top`
   sets the number and `--add NAME` adds others. It reads the published code of up
   to 300 of them.
3. It lists what each one uses that changed, with the file and line, and orders
   the projects by the worst of these, then by downloads.
4. It chooses 12 (`--count`): first one project for each change that is in use, then
   the next in order. A quarter of the places go to projects whose limits rule out the
   new version, if there are any. Up to two go to popular projects that use the library
   but nothing that changed. If one of those breaks, this analysis missed something.
   If the library has compiled code, there are no such controls, and popular projects
   that use the library fill every place that is left.
5. It writes a draft spec for each one, `NAME.json`, with its source from PyPI. If the
   project names a GitHub repository that has a tag for its version, there is also
   `NAME-tests.json` with that commit, because PyPI archives often lack the tests. Its
   test packages and command still need your attention.

| Kind | Meaning |
|---|---|
| `removed` | It uses something that is gone, or a requirement that was dropped |
| `signature` | It uses something that some earlier calls no longer fit |
| `default` | It uses something with a new default |
| `code` | It uses something whose code changed |
| `indirect` | It uses something that relies on changed code, up to two steps away |

`plan.json` holds every project with its evidence, chosen or not. A use with
`"by_name": true` was matched by the name of a method only, so it can be another
object's. `same_code_as` names a package that has the same code under another name.
The code is read inside the sandbox and never run.

`compiled` lists the compiled files, and `requirements_compared` is false if the
requirements could not be read.

The plan says where a break could be, not that there is one. It cannot see code
that is not Python, names that are built while running, or uses in a project's
tests. The same package versions always give the same plan, but the list of popular
packages and their latest versions change from day to day.

## List projects that use a library

`blast-radius dependents NAME` reads the requirements of the 5,000 most downloaded
packages on PyPI and prints those that name the library: rank, latest version, and
the requirement. `--top 15000` reads all that the
[download list](https://hugovk.dev/top-pypi-packages/) has. It cannot see
applications that are only on GitHub, or packages that need the library only
through another one.

## Track speed and failures

Off by default. `blast-radius --telemetry URL run spec.json` sends the timings and outcome of
the check to that OpenTelemetry endpoint (OTLP over HTTP) when it ends. The option goes before
the command. `BLAST_RADIUS_TELEMETRY` does the same for every `run`, `script` and `label`. Only
use an address that the user gave you. It needs two packages: `pip install opentelemetry-sdk
opentelemetry-exporter-otlp-proto-http`.

| Metric, in seconds | One measurement for each | Attributes |
|---|---|---|
| `blast_radius.check.duration` | check | `library`, `dependent`, `outcome` (the label, `script` or `error`), `reason` |
| `blast_radius.step.duration` | `fetch`, `image`, `mirror`, `setup`, `tests`, `recheck` or `script` step | `library`, `dependent`, `step`, `side`, `status` |
| `blast_radius.setup.stage.duration` | part of an install: `unpack`, `resolve`, `install` | `library`, `dependent`, `stage`, `side` |

They are exponential histograms, and each check reports as an instance of its own. So add up
the last value of each instance. Do not use `rate()`, which would miss them all. `label` sends saved results
again, and a check that is sent twice counts once. If sending fails, the helper says so and the
check's own result and exit code stay the same. A check that you stop is not sent.

The repository has a ready-made Grafana dashboard in `examples/grafana`.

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
