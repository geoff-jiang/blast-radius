# blast-radius

Find out whether a new version of a Python library breaks the projects that use
it, before it is released.

It has two parts:

- **[A skill for Claude](skills/check-release/SKILL.md).** Claude reads what
  changed in the release, finds projects that use those parts, and confirms each
  break. This is where the judgement is.
- **A sandbox helper**, the `blast-radius` command. It installs one project with
  the old and the new version of a library, changes nothing else, and runs the
  project's tests or a script of yours on both. Strangers' code stays contained,
  and the same results always get the same label. It calls no model.

## What you need

- Linux, Python 3.11+ and Docker 28+. On a Mac or Windows, use a Linux virtual machine.
- [gVisor](https://gvisor.dev/docs/user_guide/install/) registered with Docker
  (`sudo runsc install`, then reload Docker). The helper refuses to run a
  project without it, because the projects are strangers' code.
- About 4 GB of memory and 10 GB of disk for each project tested at the same time.

## Use it with Claude

In Claude Code:

```
/plugin marketplace add geoff-jiang/blast-radius
/plugin install blast-radius@blast-radius
```

Then ask, for example: "Check docstring_parser 1.0.0a1 against the projects that
use it." The plugin includes the helper, so it installs nothing else.

For other agents that support [Agent Skills](https://agentskills.io), copy
`skills/check-release/` to where they look for skills, and install the helper as below.

A check of about 12 projects takes about an hour and uses Claude the whole time.
Claude drafts messages to maintainers if you ask, but posts nothing.

**What to expect.** Read the report before you act on it. Claude chooses which
projects to test, so it can miss breaks, and two runs may not find the same ones.
It picks projects that are likely to break, so the share that broke is not a rate.

## Use the helper by itself

```sh
pipx install git+https://github.com/geoff-jiang/blast-radius@v0.2.0    # or pip, in a virtual environment
blast-radius doctor                     # run hostile code in the sandbox and check that it stays there
blast-radius dependents werkzeug        # list popular packages that use a library
blast-radius run spec.json              # run a project's tests on both versions
blast-radius script spec.json try.py    # run your script on both, and compare the output
blast-radius clean                      # remove what a killed run left behind
```

A spec names the library, its two versions and one project:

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

The [helper reference](skills/check-release/references/helper.md) has every field,
label and result file. If your network inspects TLS, pass `--ca-bundle FILE` or
set `BLAST_RADIUS_CA_BUNDLE`.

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
- Results are read from a size-capped stream, and links in it are ignored. Text
  from the sandbox is stripped of control characters before it is shown.
- Files that a script saves are kept under numbers, never under names that a tool
  on the host might run or obey.
- Containers are removed when a run ends or is stopped. If the helper is killed
  outright, they normally stop by themselves one minute after their time limit.
  Code that sets out to prevent that can, so run `blast-radius clean` as well.

Known limits: tests that need the internet fail on both sides, builds that
download from anywhere but PyPI fail, and a malicious project could forge its
own test report. The disk limit is a floor on the machine's free space, not a
quota for each run.

See [SECURITY.md](SECURITY.md) to report a way out of the sandbox.

## Develop

```sh
git clone https://github.com/geoff-jiang/blast-radius && cd blast-radius
python3 -m venv .venv && . .venv/bin/activate
pip install -e . pytest
pytest                  # tests that need Docker and gVisor are skipped without them
blast-radius run examples/toy/breaks.json
```

To release, set the same version in `pyproject.toml`, `.claude-plugin/plugin.json`,
`src/blast_radius/__init__.py`, `SKILL.md` and this file (a test checks that they agree), update `CHANGELOG.md`,
merge, and push a `v<version>` tag. Never move a tag: people install from it.

## License

[MIT](LICENSE)
