"""Measure reduced Gear frontier workloads on an installed native wheel."""
from hashlib import sha256
import argparse
import json
from pathlib import Path

from dfo_optimizer import _gear, _gear_melee
from dfo_optimizer.benchmark_host import host, measure, peak_rss_bytes, summarize
from dfo_optimizer.gear import optimize_gear
from dfo_optimizer.project_data import shared_data


def coordinates(result):
    witnesses = {row["id"]: row["metrics"] for row in result["candidates"]}
    return {
        key: {(witnesses[point]["dps"], witnesses[point][key]) for point in group["candidate_ids"]}
        for group in result["tradeoffs"]["frontiers"]
        for key in (group["metric"]["id"],)
    }


def workload(request):
    first, cold = measure(lambda: optimize_gear(request))
    warm = []
    for _ in range(5):
        result, timing = measure(lambda: optimize_gear(request))
        if result["result_hash"] != first["result_hash"]:
            raise RuntimeError("Frozen Gear benchmark result changed")
        warm.append(timing)
    return first, {
        "request": request, "result_hash": first["result_hash"],
        "status": first["status"], "termination": first["termination"], "counters": first["counters"],
        "cold_sample": cold, "warm": summarize(warm), "process_peak_rss_bytes": peak_rss_bytes(),
    }


def run():
    examples = shared_data("examples")
    workloads = {}
    for example, metrics in (
        ("budget", ["damage_per_sp", "cost_sp", "remaining_sp", "gear_gold"]),
        ("melee", ["survival_rate", "mean_ending_hp", "damage_per_sp", "mean_sp_spent"]),
    ):
        request = json.loads((examples / f"gear-{example}.json").read_text(encoding="utf8"))
        if example == "budget":
            request["marginals"] = False
        exact_limits = {"exact": True}
        if example == "melee":
            exact_limits["secondary_metrics"] = metrics[:1]
        _, baseline = workload({**request, "search": exact_limits})
        search = {**exact_limits, "secondary_metrics": metrics}
        exact, exact_report = workload({**request, "search": search})
        if not exact["exact"] or not exact["candidates"]:
            raise RuntimeError(f"Reduced {example} workload failed to exhaust its feasible domain")
        nodes = exact["total_nodes"] if "total_nodes" in exact else exact["counters"]["nodes"]
        cap = max(1, nodes * 2 // 3)
        bounded, bounded_report = workload({
            **request, "search": {**search, "exact": False, "max_nodes": cap, "wall_seconds": 0},
        })
        observed = coordinates(bounded)
        bounded_report["quality"] = {
            key: {"exact_points": len(points), "bounded_points": len(observed[key]),
                  "recall": len(points & observed[key]) / len(points) if points else None}
            for key, points in coordinates(exact).items()
        }
        workloads[example] = {"baseline": baseline, "exact": exact_report, "bounded": bounded_report}
    return {"schema_version": 1, "host": host(), "workers": 1, "workloads": workloads,
            "extensions": {module.__name__: sha256(Path(module.__file__).read_bytes()).hexdigest()
                           for module in (_gear, _gear_melee)}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.write_text(json.dumps(run(), indent=2, allow_nan=False) + "\n", encoding="utf8")
