"""Bundle the published SDK-03B measurements for an offline installed demo."""

import hashlib
import json
from pathlib import Path
from shutil import copyfile


ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "docs" / "research"
DESTINATION = ROOT / "metagraph_sdk" / "demo" / "static" / "research"
CHARTS = (
    "01-recall", "02-precision", "03-contamination", "04-completion",
    "05-tokens", "06-latency", "07-history", "08-ablation",
)


def _series(series):
    strategies = {}
    for arm, metrics in series["strategies"].items():
        usage = metrics["round_usage"]
        strategies[arm] = {
            key: metrics[key]
            for key in ("recall", "precision", "runs", "successful_runs", "errors")
        }
        strategies[arm].update(
            input_tokens=usage["prompt_tokens"]["total"],
            output_tokens=usage["completion_tokens"]["total"],
            median_round_ms=usage["duration_ns"]["median"] / 1_000_000,
        )
    comparison = series["comparisons"]["C-B"]["all_planned"]
    return {
        "model": series["provenance"]["provider"]["name"],
        "episodes": series["sample"]["episodes"],
        "repeats": series["sample"]["repeats"],
        "runs": series["sample"]["recorded_runs"],
        "strategies": strategies,
        "difference": comparison["difference"],
        "interval95": comparison["ci95"],
    }


def main():
    source_data = (SOURCE / "analysis.json").read_bytes()
    analysis = json.loads(source_data)
    results = {
        "status": "published",
        "main": _series(analysis["main"]),
        "secondary": _series(analysis["secondary"]),
        "ablation_runs": analysis["ablation"]["sample"]["recorded_runs"],
        "analysis_sha256": hashlib.sha256(source_data).hexdigest(),
    }
    DESTINATION.mkdir(parents=True, exist_ok=True)
    (DESTINATION / "results.json").write_text(
        json.dumps(results, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
        encoding="utf-8",
    )
    for name in CHARTS:
        copyfile(SOURCE / "figures" / f"{name}.png", DESTINATION / f"{name}.png")


if __name__ == "__main__":
    main()
