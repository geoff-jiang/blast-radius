# Security

Blast Radius runs strangers' code on purpose, so a way out of its sandbox is the
most serious bug it can have.

## Report a problem

Use [private vulnerability reporting](https://github.com/geoff-jiang/blast-radius/security/advisories/new),
not a public issue. Say what the code could reach, and include the smallest
project or script that shows it. Only the latest version gets fixes.

## What you install

- The plugin is this repository and nothing more: one skill, its reference page
  and the helper's Python source. It has no hooks, no MCP servers and no
  background programs, and it asks for no permission in advance. A test in
  `tests/test_release.py` fails if that changes.
- The helper has no dependencies and runs from the plugin's own folder. On first
  use it downloads `uv`, checked against a checksum in the source, and the
  official `python` image from Docker Hub, which is trusted by name.
- Plugins follow the main branch of this repository, not a tag. Claude Code keeps
  the version you installed until the version number changes and you update.
- It sends nothing about you anywhere. It reads package lists and files from
  PyPI, GitHub and hugovk.dev.

## Text from strangers

Claude reads changelogs, source and test output that strangers wrote, and some of
it could be written to steer Claude. The skill tells Claude to treat it as data,
to work outside your project, and to delete files that Claude Code would load as
instructions. The helper saves files from the sandbox under numbers, and marks text
from projects in its output. Saved logs are not marked or cleaned. None of this is certain to
work, so keep Claude's permission prompts on, and read a command before you allow it.

## What the sandbox promises

The [README](README.md#how-strangers-code-is-contained) lists the rules and
their known limits. `blast-radius doctor` checks them on your machine by running
hostile code. In short, a tested project should not be able to read your files,
credentials or environment, reach your network or the internet while its tests
run, or become root. It should also not be able to change what another project's
run uses, including packages that are kept for later runs.

It does not promise that:

- the results are honest: a malicious project can fake its own test report.
- gVisor, Docker or the Linux kernel have no bugs. For code that you have reason
  to distrust, use a machine that you can throw away.
- Claude follows every instruction in the skill. The helper enforces the sandbox,
  but Claude can also run other commands, so keep its permission prompts on.
