"""Compare already collected paired results against a reviewer-prepared reference."""
import argparse
import json
import math
from pathlib import Path
from statistics import mean


def read_json(path):
    with path.open(encoding="utf-8-sig") as handle:
        return json.load(handle)


def lookup(value, pointer):
    if pointer and not pointer.startswith("/"):
        raise ValueError(f"Invalid JSON pointer {pointer!r}")
    for part in pointer.split("/")[1:]:
        key = part.replace("~1", "/").replace("~0", "~")
        value = value[int(key)] if isinstance(value, list) else value[key]
    return value


def measure(manifest_dir, run, checks, expected_case):
    result = read_json(manifest_dir / run["result"])
    if result.get("case_id") != expected_case:
        raise ValueError(f"Result case_id differs from {expected_case!r}: {run['result']}")
    judgments = {}
    for check in checks:
        label = check["name"]
        if label in judgments:
            raise ValueError(f"Duplicate check {label!r}")
        try:
            actual = lookup(result, check["pointer"])
        except (KeyError, IndexError, TypeError):
            judgments[label] = bool(check.get("absent"))
        else:
            if check.get("absent"):
                judgments[label] = False
            elif "contains" in check:
                judgments[label] = isinstance(actual, (str, list, dict)) and check["contains"] in actual
            else:
                expected = check["equals"]
                judgments[label] = type(actual) is type(expected) and actual == expected
    readings = {}
    for field in ("seconds", "model_requests", "source_page_reads"):
        value = run.get(field)
        if value is not None and (type(value) not in (int, float) or not math.isfinite(value) or value < 0):
            raise ValueError(f"Invalid measured {field}: {value!r}")
        readings[field] = value
    return {"correct": sum(judgments.values()), "total": len(judgments), "checks": judgments, **readings}


def compare(manifest_path):
    manifest = read_json(manifest_path)
    conditions = ("baseline", "with_skill")
    pairs = []
    for entry in manifest["cases"]:
        if not entry["checks"] or not entry["pairs"]:
            raise ValueError("Each case requires reference checks and at least one paired repetition.")
        for repetition, pair in enumerate(entry["pairs"], 1):
            if (manifest_path.parent / pair["baseline"]["result"]).resolve() == (
                manifest_path.parent / pair["with_skill"]["result"]
            ).resolve():
                raise ValueError("A pair must refer to two independent result files.")
            row = {name: measure(manifest_path.parent, pair[name], entry["checks"], entry["case_id"])
                   for name in conditions}
            differences = {}
            for metric in ("correct", "seconds", "model_requests", "source_page_reads"):
                a, b = (row[name][metric] for name in conditions)
                differences[metric] = b - a if a is not None and b is not None else None
            pairs.append({"case_id": entry["case_id"], "repetition": repetition, **row, "with_skill_minus_baseline": differences})
    if not pairs:
        raise ValueError("No paired runs in the comparison manifest.")
    return {"pairs": pairs, "mean_accuracy": {name: mean(p[name]["correct"] / p[name]["total"] for p in pairs)
                                            for name in conditions}}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("manifest", type=Path)
    args = cli.parse_args()
    print(json.dumps(compare(args.manifest), ensure_ascii=True, indent=2))
