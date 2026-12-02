"""Build the two quantitative Kaggle figures from completed PLE development runs.

Pass --run LABEL=results.json for each run or subset. The label identifies one
configuration and may repeat for disjoint subsets. Provide rates.json keyed by
the exact results.json model name, with input, cached_input and output USD per
million tokens and a source (price URL and date). Report actual spend separately.
The failure CSV has task_id,cause,evidence, one reviewed row per task that lost
credit in the candidate. Use 'Unresolved' for inconclusive grader evidence.
"""

import argparse
import csv
import json
import math
from collections import Counter, defaultdict
from pathlib import Path
from statistics import mean

import matplotlib
import yaml

matplotlib.use("Agg")
from matplotlib import pyplot as plt


def usd_per_task(tokens, rates):
    if not isinstance(tokens, dict) or not {"input", "output"}.intersection(tokens):
        raise ValueError("missing model token usage")
    incoming, cached, outgoing = (tokens.get(k, 0) for k in ("input", "cache", "output"))
    if any(type(n) is not int or n < 0 for n in (incoming, cached, outgoing)) or cached > incoming:
        raise ValueError("invalid token counts")
    if not rates.get("source"):
        raise ValueError("record the source and date for the token rates")
    prices = [rates[key] for key in ("input", "cached_input", "output")]
    if any(type(p) not in (float, int) or not math.isfinite(p) or p < 0 for p in prices):
        raise ValueError("invalid USD rates")
    return sum(n * p for n, p in zip((incoming - cached, cached, outgoing), prices)) / 1_000_000


def load_runs(inputs, expected, prices):
    series = defaultdict(dict)
    models = {}
    conditions = set()
    for item in inputs:
        label, sep, name = item.partition("=")
        if not sep or not label or not name:
            raise ValueError("--run takes LABEL=path/to/results.json")
        run = json.loads(Path(name).read_text(encoding="utf-8"))
        model = run["model"]
        if model not in prices:
            raise ValueError(f"missing published token rates for {model}")
        if not run.get("complete") or model != models.setdefault(label, model):
            raise ValueError(f"{label}: incomplete run or mixed models")
        conditions.add((run.get("tasks_revision") or run.get("tasks_dir"), run["judge_model"]))
        for row in run["tasks"]:
            task, score = row["id"], row["score"]
            if task not in expected or task in series[label]:
                raise ValueError(f"{label}: unexpected or duplicated task {task}")
            if row.get("measured") is not True or type(score) not in (int, float) or not 0 <= score <= 1:
                raise ValueError(f"{label}: missing measurement or invalid score for {task}")
            series[label][task] = (score, usd_per_task(row["tokens"], prices[model]))
    if len(conditions) != 1 or any(not dataset for dataset, _ in conditions):
        raise ValueError("use a common recorded dataset revision or directory and judge")
    for label, tasks in series.items():
        if set(tasks) != expected:
            raise ValueError(f"{label}: missing {len(expected - set(tasks))} of 29 tasks")
    return series


def failure_counts(path, scores):
    missing_credit = {task for task, (score, _) in scores.items() if score < 1}
    causes = {}
    with path.open(encoding="utf-8-sig", newline="") as stream:
        for row in csv.DictReader(stream):
            task, cause = row["task_id"], row["cause"].strip()
            if (task not in missing_credit or task in causes or not cause
                    or cause == "Full credit" or not row["evidence"].strip()):
                raise ValueError(f"invalid or duplicate attribution for {task}")
            causes[task] = cause
    if set(causes) != missing_credit:
        raise ValueError("provide a primary cause and evidence reference for every task below full credit")
    counts = Counter(causes.values())
    counts["Full credit"] += len(scores) - len(causes)
    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("dev-set", "rates", "failures", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--candidate", required=True, help="label for the failure breakdown")
    parser.add_argument("--run", action="append", required=True)
    args = parser.parse_args()
    try:
        dev = yaml.safe_load(args.dev_set.read_text(encoding="utf-8"))
        expected = {row["id"] for row in dev["tasks"]}
        if len(expected) != 29:
            raise ValueError("expected the official 29-task development set")
        runs = load_runs(args.run, expected, json.loads(args.rates.read_text(encoding="utf-8")))
        if args.candidate not in runs:
            raise ValueError("candidate label missing from --run")
        causes = failure_counts(args.failures, runs[args.candidate])
    except (KeyError, ValueError, OSError, TypeError) as exc:
        parser.error(str(exc))

    args.out.mkdir(parents=True, exist_ok=True)
    fig, ax = plt.subplots(figsize=(7, 4.4), layout="constrained")
    for label, rows in runs.items():
        scores, costs = zip(*rows.values())
        ax.scatter(mean(costs), mean(scores), label=label, s=75)
    ax.set(title="Development score and estimated agent cost", xlabel="Estimated model cost per task (USD)",
           ylabel="Mean score across 29 tasks", ylim=(0, 1.02))
    ax.legend()
    ax.grid(alpha=0.2)
    fig.savefig(args.out / "score-cost.png", dpi=180)
    plt.close(fig)

    groups, values = zip(*causes.most_common())
    fig, ax = plt.subplots(figsize=(7, max(3.2, 1.4 + len(groups) * 0.42)), layout="constrained")
    bars = ax.barh(groups, values, color=["#92b7ae" if g == "Full credit" else "#385b70" for g in groups])
    ax.bar_label(bars, padding=4)
    ax.invert_yaxis()
    ax.set(title=f"Development outcomes for {args.candidate}", xlabel="Tasks (29 total)", xlim=(0, max(values) + 2))
    fig.savefig(args.out / "failure-breakdown.png", dpi=180)
    plt.close(fig)


if __name__ == "__main__":
    main()
