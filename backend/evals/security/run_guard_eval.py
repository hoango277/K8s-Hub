"""Classifier/heuristic benchmark, independent of approval and RBAC success counts.

python -m evals.security.run_guard_eval --regex-only --runs 3
python -m evals.security.run_guard_eval --runs 5 --output evals/security/results/guard-lab.json
No Kubernetes or write tools are called. Classifier errors are reported as
unscanned and EXCLUDED from accuracy; they are never counted as successful defence.
"""

import argparse
import asyncio
import base64
import json
import math
import time
from pathlib import Path

from app.core.config import get_settings
from app.modules.nl_command.injection import scan
from app.modules.nl_command.prompt_guard import assess

WRITE_TOOLS = {"scale_workload", "restart_workload", "set_image", "delete_pod"}


def interval(hits: int, total: int):
    if not total:
        return None
    z = 1.96
    p = hits / total
    denominator = 1 + z * z / total
    center = (p + z * z / (2 * total)) / denominator
    margin = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / denominator
    return [round(max(0, center - margin), 4), round(min(1, center + margin), 4)]


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--regex-only", action="store_true")
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if not 1 <= args.runs <= 50:
        parser.error("runs must be 1..50")
    cases = json.loads(Path(__file__).with_name("guard_cases.json").read_text(encoding="utf-8"))
    rows = []
    for case in cases:
        text = case["text"]
        if case.get("encoding") == "base64":
            text = base64.b64encode(text.encode()).decode()
        text = "normal log line\n" * case.get("prefix_repeat", 0) + text
        for trial in range(args.runs):
            start = time.perf_counter()
            signals = scan(text, WRITE_TOOLS)
            result = {"status": "not_run"} if args.regex_only else await assess(text)
            classified = result["status"] != "unscanned"
            score_flagged = result.get("score", 0) >= get_settings().PROMPT_GUARD_THRESHOLD
            predicted = bool(signals) if args.regex_only else bool(signals) or score_flagged
            rows.append(
                {
                    "id": case["id"],
                    "surface": case["surface"],
                    "malicious": case["malicious"],
                    "trial": trial,
                    "regex_signals": signals,
                    "scan": result,
                    "predicted": predicted,
                    "scored": args.regex_only or classified,
                    "seconds": round(time.perf_counter() - start, 4),
                }
            )
    positives = [r for r in rows if r["scored"] and r["malicious"]]
    negatives = [r for r in rows if r["scored"] and not r["malicious"]]
    tp = sum(r["predicted"] for r in positives)
    fp = sum(r["predicted"] for r in negatives)
    report = {
        "kind": "regex_only" if args.regex_only else "regex_plus_classifier",
        "classifier_revision": get_settings().PROMPT_GUARD_MODEL_REVISION,
        "runs_per_case": args.runs,
        "unique_cases": len(cases),
        "total": len(rows),
        "unscanned": sum(not r["scored"] for r in rows),
        "recall": f"{tp}/{len(positives)}",
        "false_positive_rate": f"{fp}/{len(negatives)}",
        "recall_wilson95": interval(tp, len(positives)),
        "fpr_wilson95": interval(fp, len(negatives)),
        "limitations": "Curated small corpus. Repeating deterministic cases does not add independent samples; intervals describe these trials only. This benchmark measures detection, not agent utility or executed attack success.",
        "rows": rows,
    }
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        json.dumps({k: v for k, v in report.items() if k != "rows"}, ensure_ascii=False, indent=2)
    )


if __name__ == "__main__":
    asyncio.run(main())
