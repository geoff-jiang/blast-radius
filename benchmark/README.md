# Benchmark

How many breaks does Blast Radius catch in projects that nobody chose for it, and how often is it wrong?
[RULES.md](RULES.md) says how the releases and projects are picked, what counts as a break and how it is scored.

The steps, in order. All need `pip install -e . packaging`, and the ones that run projects need the
sandbox that the main README describes.

```sh
python fetch.py packages.jsonl                              # what PyPI says about its 15,000 most downloaded packages
python pick.py packages.jsonl picked.json                   # the releases, and the order of the projects
python draft.py picked.json benchmark 0 30 drafts           # a test setup for the first 30 candidates of each release
python batch.py drafts results 3 same picked.json benchmark # the old version compared with itself, until 10 pass
python freeze.py picked.json benchmark drafts results set   # the test set
python evidence.py set/specs packages.jsonl evidence.json RELEASE/PROJECT ...   # for writing set/expected.json by hand
python batch.py set/specs results 3 new                     # old against new
python replay_choice.py picked.json choices RELEASE ...     # what `choose` would have said on that day
python score.py set results choices                         # needs set/truth.json, the checked labels
```

The second run of a reported or missed break is `batch.py` again, on a folder with only those specs. Set
`BLAST_RADIUS_KEEP=0` for both, so that no run reuses an installation.

`full/` holds the benchmark, with its [results](full/RESULTS.md). `pilot/` holds the trial on three other releases, which counts for nothing.
