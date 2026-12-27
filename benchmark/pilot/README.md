# Pilot, 2026-12-27

A trial of the rules and scripts on 3 releases that are not in the benchmark: ipykernel 7.0.0,
importlib-resources 7.0.0 and datasets 5.0.0. Its numbers count for nothing.

- 14 projects went through the same-version check, out of order and not all that were drawn. 6 passed it. The others
  could not be installed (2), had too few passing tests (4), or their suite hung or crashed (2).
- None of the 9 checks that could be compared said that something broke, as it should be when nothing changed.
- The 6 were then run on the new version. No project broke, and none was expected to. So the pilot shows that the
  steps work, but not that they catch a break.
- `choose` said that 4 of the 6 use something that changed.
- One check takes from half a minute to 8 minutes, or up to 30 if a suite hangs.

What it changed in the rules, before anything in the benchmark was run:

- A requirement that applies only to older Pythons no longer counts as using the library.
- If GitHub has no tag for a version, the archive on PyPI is used. That and a higher size limit raised the share of
  candidates with a setup from 46% to 84%, now also leaving out projects whose limits rule out a version.
- 5 passing tests are enough, not 10, because small projects are part of what people use.
- Projects that get their version from git through hatch-vcs can be installed.
- A suite gets 10 minutes, not 15. The evidence covers a year after a release, not half a year.
