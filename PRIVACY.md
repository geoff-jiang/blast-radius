# Privacy

Blast Radius has no server, no account and no analytics. Its authors receive
nothing from it.

## What leaves your machine

To do its work, the helper downloads public files from these services:

| Service | What for |
|---|---|
| PyPI (`pypi.org`, `files.pythonhosted.org`) | Package details, packages, and the `uv` installer |
| GitHub (`github.com`, `codeload.github.com`) | Release tags and source of the projects it tests |
| Docker Hub | The official `python` image |
| `hugovk.dev` | The list of popular packages |

As with any download, each service sees your IP address and which file you asked
for, such as a package's name and version. The helper sends no password, token or
file of yours. Each service handles what it sees under its own privacy policy:
[PyPI](https://policies.python.org/pypi.org/Privacy-Notice/),
[GitHub](https://docs.github.com/en/site-policy/privacy-policies/github-general-privacy-statement),
[Docker](https://www.docker.com/legal/privacy/).
`hugovk.dev` is a personal website.

If you choose to share work through a Redis server of yours (`batch --redis`), the specs
and labels go there, and stay for up to a week. Nothing goes there otherwise.

Claude also reads changelogs and source on the web, and may search the web and
GitHub for projects. What you type, and what Claude reads, is handled by Claude
under your agreement with Anthropic. That includes test output and source from a
local build, if you ask to check one.

### Timings, only if you turn them on

If you pass `--telemetry URL` or set `BLAST_RADIUS_TELEMETRY`, the helper also sends the
timings of each check to that address, and nowhere else. It sends the names of the library
and the project, how long each step took and how it ended, the label and its reason, the
version of the helper, and the ID of the run. It does not send paths, test names, output,
or the name of your machine. The OpenTelemetry library that it uses also adds any headers
you have set in `OTEL_EXPORTER_OTLP_HEADERS`. This is off by default, and the authors of
Blast Radius never receive it.

## What stays on your machine

Downloads, logs and reports are saved in a temporary folder, or in the folder
that you choose, and Docker keeps the sandbox images. They stay until you delete
them. Docker also keeps a copy of each project with its installed packages, for the
next run, and a list of those is in `~/.cache/blast-radius`. The oldest go when there
are more than 50 or the disk fills up, and `blast-radius clean --all` removes them
all. Without `--all`, it removes only what a killed run left behind.

Public packages can name their authors. Blast Radius does not look for personal
data or collect it, but such names can be in the files it downloads.

## Questions

Open an [issue](https://github.com/geoff-jiang/blast-radius/issues), or report a
security problem [in private](https://github.com/geoff-jiang/blast-radius/security/advisories/new).
