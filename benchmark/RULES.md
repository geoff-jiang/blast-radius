# Rules of the benchmark

Written before any project was run against a new version. After the test set is frozen, a rule changes
only with an entry under "Changes" at the end that says what changed, when, and what was known by then.

The question is what a maintainer would ask: **if my release breaks projects, does Blast Radius
notice, and when it says that something broke, is that true?** There are two parts, measured apart:

- **The runner** (`blast-radius run`): does it give a project the right label?
- **The choice** (`blast-radius choose`): does it point at the projects that break?

The first benchmark had 40 projects on 4 releases. Its projects were chosen because their breaks were
documented, so it could not say how often Blast Radius misses something. Here nobody chooses.

## Releases

`pick.py` goes down PyPI's most downloaded packages (the list of 2026-12-01, saved on 2026-12-27) and
takes the first 24 libraries for which all of this holds:

- At least 25 of the 15,000 most downloaded packages need it, without any extra, on Linux with the Python
  version used here (3.11 for releases from 2023, and otherwise 3.12).
- It published a new major version from July 2023 to June 2026. The latest one counts. The old
  version is the highest one that was out before it. Version numbers made from a date do not count
  as major versions.
- Every wheel of both versions is pure Python, because `choose` cannot compare compiled code.
- At least 20 projects used it on that day and allow both versions.
- Blast Radius was not built or tried on it.

June 2026 is the end because it leaves projects half a year to react, which the expected results need.
The next 3 libraries in the same order are the pilot. They were used to try out these rules and scripts
and are not part of any score.

## Projects

For each release, the pool is every one of the 15,000 packages that needs the library today and needed
it on the day of the release, at the version it had then. The order inside a pool is the SHA-256 of
`RELEASE/NAME`, so it is as good as random and anyone can repeat it.

Projects whose limits rule out one of the versions are counted and left out, because nothing can break for
their users yet. Going down the order, the first 10 others that pass all of these are in the test set:

1. There are pytest files in its source for that version: on GitHub, if there is a tag for it, or else in
   its archive on PyPI.
2. The source is at most 200 MB.
3. `draft.py` writes a setup for its tests. The same rules apply to all, and no setup is edited by hand.
4. **Same-version check:** Blast Radius compares the old version *with itself*. At least 5 tests pass
   in it, at least half of the tests that ran pass, and the suite ends within 10 minutes.

No step looks at the new version, at a changelog, or at what `choose` says. A release
with fewer than 10 such projects has fewer. If the total is under 200, the next libraries in the order are added.
Every project that was tried is listed with the reason it is not in the set.

## Expected results

Written for every project in the set, before it is run on the new version. The evidence is what the
project itself did in the year after the release, or until 2026-12-27: its version limits, and what changed between the
source of its tagged version and of its last version in that time, in lines that mention the library.

| Expected | When |
|---|---|
| `breaks` | The project says that the new version broke it, or it changed code or tests in a way that is needed for the new version and that the old code would fail without. |
| `unclear` | It only ruled out the new version, or the reason for a change cannot be told. |
| `no sign` | None of that. This is weak: a break that nobody noticed looks the same. |

Each `breaks` and `unclear` has the lines it rests on, and says whether users or only the project's
tests are hit.

## The run

`blast-radius run` with its defaults, on the drafted setup, with packages as of one second after the
release. One attempt for each project. A run is repeated only if the machine failed (the network, the
disk or Docker), and that is written down.

## What is true

A label is checked in these cases, by a second run that starts from nothing and by reading the failures:

- **Every `broke`.** It is a real break if the same tests fail again in the second run, and the failure
  can be traced to something that the release changed, including what it requires. Otherwise it is a
  false alarm.
- **Every `breaks` that did not get the label `broke`.** It is a miss, whatever the reason. The reason
  is written down: no test reaches it, it could not be tested, or the label is wrong. If it turns out
  that the expected result was wrong, it stays in the main number as a miss and the note says so.

A break is a **user break** if the project's own code fails, and a **test break** if only its tests do.

## Scores for the runner

- **Documented breaks caught:** `breaks` that were labelled `broke`, of all `breaks`.
- **False alarms:** `broke` labels that are not real breaks, of all `broke` labels.
- **False alarms with nothing changed:** same-version checks that said `broke`, of all that could be
  compared, including projects that did not make it into the set. This one needs no judgement.
- **Not tested:** `could_not_test`, of all projects.
- **Setups that worked:** projects that passed the same-version check, of those that had a setup. The
  set holds only projects that can be tested, so this number belongs beside the others.

## Scores for the choice

`choose` normally reads today's versions, so `replay_choice.py` gives its rules the pool as it was on the
day of the release. It uses the same code to compare, to rank and to pick. The truth is the set's real
breaks, plus the documented ones that the runner missed.

- **Breaks pointed at:** broken projects that `choose` says use something that changed, of all broken
  projects.
- **How much that narrows it down:** the share that broke among the projects it points at, beside the
  share among the others.
- **Breaks picked:** broken projects that are among its 12 picks for the release, of all broken
  projects, beside what picking 12 at random from the pool would give.

## How they are reported

Counts first, then the rate with a 95% Wilson interval. User breaks and test breaks are given together
and apart. There is a table for each release. Nothing is left out: what could not be tested, what was
missed and every false alarm is listed. A number quoted elsewhere must say what it counts, such as
"of N documented breaks".

What this cannot show: breaks in projects without a public test suite, in compiled libraries, or in
projects outside the 15,000; and how many breaks nobody has noticed. A project that stopped using the
library since then is not in the pool either.

## Changes

2026-12-27, before any project was run on a new version:

- The rules did not say how often a same-version check is repeated when the disk fills up. It is once, with at
  most one other check at the same time. Projects with PyTorch need 15 GB or more each, so some of them, mostly
  users of huggingface-hub and transformers, are left out for that reason. `tried.json` lists them.

