# Results, 2026-12-28

220 projects on 24 new major versions, run with Blast Radius at commit `3113ef1`. The numbers follow
[../RULES.md](../RULES.md) and come from `score.py`. Intervals are 95% Wilson intervals.

**It found 13 real breaks and raised 1 false alarm. Of the 5 breaks that the projects themselves had documented, it caught 2.**
The other 11 real breaks had no such record. One of those projects, pytenable, had ruled out the new version without
saying why.

| | |
|---|---|
| Real breaks found | 13: 10 hit users, 3 hit only the project's tests |
| False alarms, of all `broke` labels | 1 of 14 (7%, 1% to 31%) |
| False alarms with nothing changed, old version against itself | 0 of 273 (0% to 1%) |
| Documented breaks caught | 2 of 5 (40%, 12% to 77%). Users: 2 of 3. Tests: 0 of 2 |
| Not tested | 8 of 220 (4%, 2% to 7%) |
| Setups that worked | 220 of 492 (45%, 40% to 49%) |

All labels: 116 `already_failing` (some tests fail on both versions, and nothing new failed), 80 `unaffected`, 14 `broke`,
8 `could_not_test`, 2 `flaky`.

## The real breaks

The same tests failed in a second run that started from nothing, and each failure was traced to the release.

| Project | Hits | Cause |
|---|---|---|
| chardet-6.0.0/dataflows-tabulator | users | chardet.detect() names another encoding for the same bytes, and the project reads files with it |
| chardet-6.0.0/tabulator | users | chardet.detect() names another encoding for the same bytes, and the project reads files with it |
| chardet-6.0.0/prance | users | chardet.detect() returns no encoding for its file, and prance/util/fs.py calls .lower() on it |
| flask-3.0.0/flask-restful | tests | its tests import flask.signals.signals_available, which is gone |
| flask-3.0.0/flask-seasurf | users | flask_seasurf.py imports flask._app_ctx_stack, which is gone |
| marshmallow-4.0.0/flask-accepts | users | flask_accepts/utils.py imports marshmallow.__version_info__, which is gone |
| marshmallow-4.0.0/flask-apispec | users | flask_apispec/wrapper.py reads marshmallow.__version__, which is gone |
| marshmallow-4.0.0/paramtools | users | its schemas use Schema.context, which is gone |
| marshmallow-4.0.0/pytenable | users | its schemas use default= and pass_many=, and import marshmallow.utils.EXCLUDE, all gone |
| marshmallow-4.0.0/safety | users | its schemas use post_dump(pass_many=), which is gone, and the check command fails |
| redis-8.0.0/celery-redbeat | tests | the client now opens with the HELLO command, which the fake server that its tests pin does not know |
| starlette-1.0.0/cadwyn | users | it calls TemplateResponse(name, context), which is gone |
| starlette-1.0.0/sqladmin | tests | a test uses the decorator Starlette.route, which is gone, and another expects a session cookie that is no longer sent when the session did not change |

`dataflows-tabulator` is a fork of `tabulator`, so those two are one break in two projects.

## The false alarm

`huggingface-hub-1.0.0/truss`. The same test failed both times, but only as part of the whole suite. Another test
leaves a module behind that upsets `inspect.stack()`, and no change in huggingface-hub explains it.

## The misses

- `ipython-9.0.0/ipykernel` (tests): pytest ran only 10 of its tests, because the project's `testpaths` names a folder and
  a folder inside it. Pointed at `tests/test_start_kernel.py`, Blast Radius says `broke`, with the expected failure.
- `pytest-9.0.0/pytest-rerunfailures` (users): no test of that version reaches it.
- `transformers-5.0.0/tinker-cookbook` (tests): the tests that would show it download a tokenizer, and the sandbox has no
  network. They fail on both versions.

## Not tested, and flaky

- The limits of the project or of something it needs rule out the new version: `chardet-6.0.0/debian-inspector`,
  `chardet-6.0.0/readability-lxml`, `flask-3.0.0/firebase-functions`, `openai-2.0.0/composio`, `openai-2.0.0/ragas`,
  `transformers-5.0.0/unstructured-inference`.
- `huggingface-hub-1.0.0/smolagents`: a dependency would have to be built with Rust.
- `pytest-9.0.0/syrupy`: a test that was expected to fail now passes, so there was no result to compare with.
- Flaky: `flask-3.0.0/locust`, `huggingface-hub-1.0.0/optimum-quanto`.

## Which projects `choose` would have pointed at

It pointed at all 16 projects with a known break, but also at 154 others: 170 of 220. Of those 170, 9% broke (6% to 15%), and none of
the other 50 did (0% to 7%). Its 12 picks for each release held 7 of the 16. Picking 12 at random would be
expected to hold 3.7.

## Each release

| Release | Projects | Labelled broke | Real | Documented | Caught | Not tested |
|---|---|---|---|---|---|---|
| setuptools-82.0.0 | 10 | 0 | 0 | 0 | 0 | 0 |
| pytest-9.0.0 | 10 | 0 | 0 | 1 | 0 | 1 |
| starlette-1.0.0 | 10 | 2 | 2 | 1 | 1 | 0 |
| platformdirs-4.0.0 | 10 | 0 | 0 | 0 | 0 | 0 |
| pathspec-1.0.0 | 10 | 0 | 0 | 0 | 0 | 0 |
| rich-15.0.0 | 10 | 0 | 0 | 0 | 0 | 0 |
| tenacity-9.0.0 | 10 | 0 | 0 | 0 | 0 | 0 |
| openai-2.0.0 | 10 | 0 | 0 | 0 | 0 | 2 |
| importlib-metadata-9.0.0 | 10 | 0 | 0 | 0 | 0 | 0 |
| huggingface-hub-1.0.0 | 5 | 1 | 0 | 0 | 0 | 1 |
| cachetools-7.0.0 | 10 | 0 | 0 | 0 | 0 | 0 |
| requests-oauthlib-2.0.0 | 10 | 0 | 0 | 0 | 0 | 0 |
| more-itertools-11.0.0 | 10 | 0 | 0 | 0 | 0 | 0 |
| redis-8.0.0 | 10 | 1 | 1 | 0 | 0 | 0 |
| cloudpickle-3.0.0 | 5 | 0 | 0 | 0 | 0 | 0 |
| flask-3.0.0 | 10 | 2 | 2 | 0 | 0 | 1 |
| chardet-6.0.0 | 10 | 3 | 3 | 0 | 0 | 2 |
| langchain-core-1.0.0 | 7 | 0 | 0 | 0 | 0 | 0 |
| transformers-5.0.0 | 3 | 0 | 0 | 1 | 0 | 1 |
| ipython-9.0.0 | 10 | 0 | 0 | 1 | 0 | 0 |
| xmltodict-1.0.0 | 10 | 0 | 0 | 0 | 0 | 0 |
| paramiko-5.0.0 | 10 | 0 | 0 | 0 | 0 | 0 |
| marshmallow-4.0.0 | 10 | 5 | 5 | 1 | 1 | 0 |
| termcolor-3.0.0 | 10 | 0 | 0 | 0 | 0 | 0 |

## What to keep in mind

- 5 documented breaks are few, so the share caught is known only roughly. For 60 projects there was no later version to
  look at, and for 10 the sources could not be read, so "no sign" says nothing about those.
- The set holds only projects whose tests worked in the sandbox. More than half of the setups did not.
- `transformers` and `huggingface-hub` have 3 and 5 projects, because many that use them need too much disk or time.
- 13 breaks in 220 projects is not the share of all projects that a major version breaks. Projects whose limits ruled out
  the new version were left out from the start.
- One reading of the evidence, without a second reader, decided what is real. `truth.json` gives the reason for each.
