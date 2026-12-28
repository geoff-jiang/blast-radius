"""Work out the scores in RULES.md.

usage: score.py TESTSET_DIR RESULTS CHOICES

TESTSET_DIR holds testset.json, tried.json, expected.json, and truth.json with the checked labels.
expected.json: {ID: {"expected": "breaks" | "unclear" | "no sign", "hits": "users" | "tests" | null, ...}}
truth.json: {ID: {"real": true | false, "hits": "users" | "tests" | null, ...}}, for each project that RULES.md says to check
"""
import json
import math
import sys
from collections import Counter
from pathlib import Path

from blast_radius import labels


def wilson(hits, total, z=1.96):
    if not total:
        return None
    p, spread = hits / total, z * z / total
    middle, width = p + spread / 2, z * math.sqrt(p * (1 - p) / total + spread / total / 4)
    return max(0, (middle - width) / (1 + spread)), min(1, (middle + width) / (1 + spread))


def share(hits, total):
    if not total:
        return "0 of 0"
    low, high = wilson(hits, total)
    return f"{hits} of {total} ({hits / total:.0%}, 95% interval {low:.0%} to {high:.0%})"


def label_of(run):
    if not run["results"]:
        return "could_not_test"
    return labels.label_directory(run["results"])["label"]


def score(testset, tried, expected, truth, label, choices):
    """The scores, as {name: text}. `label` and `choices` map a project's id to its label and to what `choose` said."""
    ids = [project["id"] for project in testset]
    missing = [i for i in ids if i not in label or i not in expected]
    if missing:
        raise SystemExit(f"no label or no expected result for {len(missing)} projects, such as {missing[0]}")
    documented = [i for i in ids if expected[i]["expected"] == "breaks"]
    alarms = [i for i in ids if label[i] == "broke"]
    unchecked = [i for i in {*alarms, *documented} if i not in truth]
    if unchecked:
        raise SystemExit(f"{len(unchecked)} labels were not checked, such as {sorted(unchecked)[0]}")
    broken = [i for i in ids if i in truth and truth[i]["real"]]
    lines = {"Projects": f"{len(ids)} on {len({p['release'] for p in testset})} releases",
             "Labels": ", ".join(f"{name} {count}" for name, count in Counter(label[i] for i in ids).most_common())}
    lines["Real breaks found"] = ", ".join([f"{sum(truth[i]['real'] for i in alarms)}"] + [
        f"{sum(truth[i]['real'] and truth[i].get('hits') == who for i in alarms)} that hit {who}" for who in ("users", "tests")])
    lines["Documented breaks caught"] = share(sum(label[i] == "broke" for i in documented), len(documented))
    for who in ("users", "tests"):
        some = [i for i in documented if expected[i]["hits"] == who]
        lines[f"  that hit {who}"] = share(sum(label[i] == "broke" for i in some), len(some))
    lines["False alarms, of all 'broke' labels"] = share(sum(not truth[i]["real"] for i in alarms), len(alarms))
    compared = [t for t in tried.values() if t.get("label") and t["label"] != "could_not_test"]
    lines["False alarms with nothing changed"] = share(sum(t["label"] == "broke" for t in compared), len(compared))
    lines["Not tested"] = share(sum(label[i] == "could_not_test" for i in ids), len(ids))
    had_setup = [t for t in tried.values() if "label" in t or (t["problem"] or "").startswith("the run failed")]
    lines["Setups that worked"] = share(sum(t["problem"] is None for t in had_setup), len(had_setup))
    pointed = [i for i in ids if choices[i]["worst"]]
    others = [i for i in ids if not choices[i]["worst"]]
    lines["Breaks that choose points at"] = share(sum(i in pointed for i in broken), len(broken))
    lines["Share that broke, where choose points"] = share(sum(i in broken for i in pointed), len(pointed))
    lines["Share that broke, elsewhere"] = share(sum(i in broken for i in others), len(others))
    lines["Breaks among its 12 picks"] = share(sum(bool(choices[i]["chosen"]) for i in broken), len(broken))
    lines["  if 12 were picked at random"] = f"{sum(min(1, 12 / choices[i]['pool']) for i in broken):.1f} expected"
    return lines


def table(testset, expected, truth, label):
    """The counts of each release, as rows of a Markdown table."""
    rows = ["| Release | Projects | Labelled broke | Real | Documented | Caught | Not tested |", "|---|---|---|---|---|---|---|"]
    for release in dict.fromkeys(project["release"] for project in testset):
        ids = [project["id"] for project in testset if project["release"] == release]
        broke = {i for i in ids if label[i] == "broke"}
        documented = {i for i in ids if expected[i]["expected"] == "breaks"}
        rows.append(f"| {release} | {len(ids)} | {len(broke)} | {sum(truth[i]['real'] for i in broke)} | {len(documented)} "
                    f"| {len(broke & documented)} | {sum(label[i] == 'could_not_test' for i in ids)} |")
    return rows


def main(folder, results, choices):
    read = lambda path: json.loads(Path(path).read_text())
    testset, runs = read(Path(folder, "testset.json")), read(Path(results, "new.json"))
    said = {}
    for release in {project["release"] for project in testset}:
        plan = read(Path(choices, f"{release}.json"))
        for project in plan["projects"]:
            said[f"{release}/{project['name']}"] = {"worst": project["worst"], "chosen": project["chosen"], "pool": plan["read"]}
    # `choose` reads only the most downloaded part of a large pool. It says nothing about the rest.
    unread = [project["id"] for project in testset if project["id"] not in said]
    said |= {name: {"worst": None, "chosen": None, "pool": None} for name in unread}
    expected, truth = (read(Path(folder, f"{name}.json")) for name in ("expected", "truth"))
    label = {name: label_of(run) for name, run in runs.items()}
    for name, text in score(testset, read(Path(folder, "tried.json")), expected, truth, label, said).items():
        print(f"{name}: {text}")
    print(f"Projects that choose did not read: {len(unread)}")
    print("", *table(testset, expected, truth, label), sep="\n")


if __name__ == "__main__":
    main(*sys.argv[1:])
