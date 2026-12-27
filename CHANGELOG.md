# Changelog

## 0.3.1 (not released yet)

- `choose` now sees uses of a class or function that shares its name with the module it is
  in, as in `from croniter import croniter`. It used to miss them, and could offer such
  projects as controls that use nothing that changed.
- `choose` says when a library has compiled code, which it cannot compare. It then picks
  popular projects and calls none of them a control.
- `choose` compares the requirements of a local wheel, source archive or folder, and says so
  if it cannot. It also says when version limits were not checked.
- `run` and `script` use again what an earlier run installed, if everything that went into
  it is the same. `--fresh` installs it again, and `clean --all` removes what was kept.
- The skill no longer counts controls toward the answer "no".
- Added `blast-radius batch`, which checks many projects at the same time, each in a process
  of its own. With `--redis`, `blast-radius worker` processes on several machines share the
  work. Redis is optional, and nothing else needs it.
- `run --json` prints the verdict as JSON.
- Added `--telemetry URL`, which sends the timings and outcome of each check to an
  OpenTelemetry endpoint of your own. It is off by default and needs the `telemetry`
  extra. `examples/grafana` has a dashboard for it that runs on your machine.
- `result.json` has `step_seconds`: how long it took to fetch the source, build the image
  and start the package mirror, and how long a check of a batch waited (`queue`).
- Added an icon, a privacy page, and a list in the README of what the plugin
  runs, sends and fetches.

## 0.3.0 (2026-12-26)

- The skill is now written for maintainers who are about to release. It answers
  "issues found: yes, only expected ones, no, or not sure", and gives the cause and
  the next step for each.
- Added `blast-radius choose`, which works out what a release changed and which popular
  projects to test because of it, with the line where each one uses a change. Fixed
  rules make the choice, not Claude.
- Added `ignore_limits` to specs, to see what will break once a project allows the
  new version. Such projects could not be tested before.
- `run` says how many tests were skipped, and how many failed because the sandbox has no
  internet.
- Added `folder` to specs, for a repository that holds several projects.
- Fixed the example in the README and the helper reference, which left out test
  packages that Flask-Login needs and so ended in `could_not_test`.

## 0.2.0 (2026-12-26)

- Added the `check-release` skill, and packaged it as a Claude Code plugin.
- Added `blast-radius script`, which runs one script on both versions and
  compares the output. It finds breaks that raise no error and that tests miss.
- Added `blast-radius dependents`, which lists popular packages that use a library.
- Added `blast-radius clean`. Stopping the command now removes its containers, and
  containers normally stop by themselves if it is killed.
- A project where nothing passes on the old version is now `could_not_test`, not
  `already_failing`. So is one where more tests stopped running on the new
  version than still pass, which used to be `unaffected`.
- An untrusted network certificate is now explained instead of failing the install.
- Text from the sandbox can no longer fake the command's own output.
- The plugin includes the helper, so using the skill installs nothing else.
- Files saved from the sandbox get numbers for names, so that no tool runs or obeys them.
- Added `blast-radius --version`.
- Removed `blast-radius report`. The skill has Claude write the report.

## 0.1.0

- First version: `run`, `label`, `report` and `doctor`.
