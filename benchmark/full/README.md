# The benchmark

**[RESULTS.md](RESULTS.md)** has the scores. The test set was frozen on 2026-12-27.

220 projects on 24 releases. Chosen and judged by [../RULES.md](../RULES.md), with Blast Radius at commit `3113ef1`,
before any of them was run on a new version.

- `releases.jsonl`: the releases, and the order of the projects for each.
- `tried.json`: every project that came before the last one taken, and why it was left out.
- `testset.json` and `specs/`: the projects, and how each is run.
- `expected.json`: what each project's own history says. `looked_at` holds the tested version and the last one in the
  year after the release. Where that is null, there was no later version, so "no sign" says nothing at all.
- `labels.json`: what Blast Radius said about each project on the new version.
- `truth.json`: whether each reported and each documented break is real, and why.
