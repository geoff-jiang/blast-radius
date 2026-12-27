# blast-radius

[![Test](https://github.com/geoff-jiang/blast-radius/actions/workflows/test.yml/badge.svg)](https://github.com/geoff-jiang/blast-radius/actions/workflows/test.yml)

Before you release a Python library, find out whether it breaks the projects that use it.

**TL;DR:** a Claude skill that runs real projects on the old and the new version, in
a sandbox, and reports what broke. In a test on 40 projects, its sandbox helper caught
all 17 known breaks with no false alarms ([details](#proof)).

## Quick start

Needs Linux, Python 3.11+, Docker 28+ and [gVisor](https://gvisor.dev/docs/user_guide/install/).
In Claude Code:

```
/plugin marketplace add geoff-jiang/blast-radius
/plugin install blast-radius@blast-radius
```

Then ask, for example:

- "Check qrcode 9.0rc3 against the projects that use it."
- "Does Flask-Login 0.6.2 still work if werkzeug goes from 2.3.7 to 3.0.0?"
- "Which projects did click 8.2.0 break, and why?"

## At a glance

| | |
|---|---|
| **You give it** | A library and a version, released or not |
| **It does** | Works out what changed, picks about 12 projects that use it, runs each on both versions |
| **You get** | Issues found: yes, only expected ones, no, or not sure. For each issue: whom it hits, the cause in your code, the proof and the next step |
| **Takes** | About an hour, using Claude the whole time |
| **Posts anything?** | No. It drafts a message to a maintainer if you ask |
| **Can it miss a break?** | Yes. "Nothing found" is not proof that a release is safe |

## Proof

| Test | Result |
|---|---|
| 17 projects known to have broken on httpx 0.28.0, click 8.2.0 or werkzeug 3.0.0 | 17 caught |
| 21 projects with no known break on those releases or packaging 25.0 | 0 false alarms |
| 2 projects that do not allow the new version | 2 reported as "could not test" |
| Does `choose` point to those 17 projects? | 16, each using something that changed. The other uses httpx only in its tests |
| qrcode 9.0rc3, a pre-release | Found payment slips from qrbill that no longer scan, with no error and all its tests passing |
| Setup time for the 40 projects in the first three rows, when checked again | Median 10.8 s to 0.4 s, 95th percentile 17.2 s to 0.9 s. A first check takes as long as before |
| This repository's own tests | 274, of which 24 use the real sandbox ([latest runs](https://github.com/geoff-jiang/blast-radius/actions/workflows/test.yml)) |

`batch` checked 33 of those 40 projects in 6.6 and 6.8 minutes with 4 workers, and in 16.8
minutes one at a time: about 295 projects an hour instead of 118, or 2.5 times as fast. Every
project got the same label. That was on one virtual machine with 4 processors and 16 GB of
memory, and leaves out the 7 slowest projects, which had taken over 5 minutes each.

The first three rows measure the sandbox helper on projects chosen in advance, and were
run on its first version. The current version gives the saved results the same labels.
`choose` also points to projects that turned out fine: it says where to look, and
running them says what breaks. So the share of projects that broke is not a rate.

---

## Technical details

### Requirements

- Linux, Python 3.11+ and Docker 28+. On a Mac or Windows, use a Linux virtual machine.
- [gVisor](https://gvisor.dev/docs/user_guide/install/) registered with Docker
  (`sudo runsc install`, then reload Docker). The helper refuses to run a
  project without it, because the projects are strangers' code.
- About 4 GB of memory and 10 GB of disk for each project tested at the same time.
- Claude Code. The skill cannot run where there is no Docker, such as Claude chat.

If a check will not start, run `blast-radius doctor`, or ask Claude to. It says what
is missing. For anything else, open an [issue](https://github.com/geoff-jiang/blast-radius/issues).

### What it runs, sends and fetches

- **Runs:** Python and Docker on your machine, and the projects' code only inside the
  sandbox. It has no hooks, no MCP servers and nothing that runs in the background.
- **Fetches:** packages and the `uv` installer from PyPI, source from GitHub, the
  official `python` image from Docker Hub, and a list of popular packages from
  hugovk.dev. Claude also reads changelogs and source on the web.
- **Sends:** only those download requests and searches. No analytics, and none of your
  passwords, tokens or files. If you turn on `--telemetry`, timings also go to the
  address you give, and nowhere else. See [PRIVACY.md](PRIVACY.md).
- **Keeps:** downloads, logs and reports in a temporary folder, and the sandbox images
  in Docker, until you delete them. Installed packages stay in Docker too, so that
  checking the same thing again is quick. `blast-radius clean --all` removes those.

### The two parts

- **[A skill for Claude](skills/check-release/SKILL.md).** Claude uses each project
  as its users do, traces each break to its cause, and says what to do about it. This
  is where the judgement is.
- **A sandbox helper**, the `blast-radius` command. It installs one project with
  the old and the new version of a library, changes nothing else, and runs the
  project's tests or a script of yours on both. It also chooses the projects, from
  what changed and who uses it. The same inputs always give the same choice and the
  same label. It calls no model.

The Claude Code plugin includes both. For other agents that support
[Agent Skills](https://agentskills.io), copy `skills/check-release/` to where
they look for skills, and install the helper as below.

### Use the helper by itself

```sh
pipx install git+https://github.com/geoff-jiang/blast-radius@v0.3.1    # or pip, in a virtual environment
blast-radius doctor                     # run hostile code in the sandbox and check that it stays there
blast-radius choose qrcode --old 8.2 --new 9.0rc3    # what changed, and which projects to test
blast-radius dependents werkzeug        # list popular packages that use a library
blast-radius run spec.json              # run a project's tests on both versions
blast-radius batch plan/*-tests.json    # do that for many projects at the same time
blast-radius script spec.json try.py    # run your script on both, and compare the output
blast-radius clean                      # remove what a killed run left behind
blast-radius clean --all                # and the installed packages kept for later runs
```

A spec names the library, its two versions and one project:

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

The [helper reference](skills/check-release/references/helper.md) has every field,
label and result file, and how several machines can share the work. If your network
inspects TLS, pass `--ca-bundle FILE` or
set `BLAST_RADIUS_CA_BUNDLE`.

### Track speed and failures

Off by default. With `--telemetry URL`, or `BLAST_RADIUS_TELEMETRY` set, the helper sends
the timings and outcome of each check to an [OpenTelemetry](https://opentelemetry.io) endpoint
that you choose. [examples/grafana](examples/grafana/README.md) has a Grafana dashboard for
them that runs on your own machine: p50 and p95 for each step, the slowest projects, and
which checks failed and why.

### How the two sides stay the same

- The old side is resolved first. The new side starts from those exact versions
  and changes one only if the new library requires it. Every difference is listed
  in `environment_changes`.
- Both use the same image, Python, paths, environment variables, limits and date cutoff.
- Each test run gets a fresh container and an untouched copy of the source.

### How strangers' code is contained

- All of it, including build steps, runs under gVisor as an unprivileged user
  with no capabilities and with limits on memory, processes and time.
- The host downloads archives but never unpacks or runs them.
- Tests have no network. Builds can reach only a read-only PyPI mirror that
  accepts `GET` for package pages and files. They get no tunnel to the outside.
- No host directory is mounted except a read-only one holding that run's inputs.
- Results are read from a size-capped stream, and links in it are ignored. Text
  from the sandbox is stripped of control characters before it is shown.
- Files that a script saves are kept under numbers, never under names that a tool
  on the host might run or obey.
- What one project installed is used again only for the same project, with the same
  inputs, so it cannot tamper with another project's packages. It is read-only once installed.
- Containers are removed when a run ends or is stopped. If the helper is killed
  outright, they normally stop by themselves one minute after their time limit.
  Code that sets out to prevent that can, so run `blast-radius clean` as well.

Known limits: tests that need the internet fail on both sides, builds that
download from anywhere but PyPI fail, and a malicious project could forge its
own test report. The disk limit is a floor on the machine's free space, not a
quota for each run.

See [SECURITY.md](SECURITY.md) to report a way out of the sandbox.

### Develop

```sh
git clone https://github.com/geoff-jiang/blast-radius && cd blast-radius
python3 -m venv .venv && . .venv/bin/activate
pip install -e '.[redis]' pytest
pytest                  # tests that need Docker and gVisor, or redis-server, are skipped without them
blast-radius run examples/toy/breaks.json
```

To release, set the same version in `pyproject.toml`, `.claude-plugin/plugin.json`,
`src/blast_radius/__init__.py`, `SKILL.md` and this file (a test checks that they agree), update `CHANGELOG.md`,
merge, and push a `v<version>` tag. Never move a tag: people install from it.

## License

[MIT](LICENSE)
