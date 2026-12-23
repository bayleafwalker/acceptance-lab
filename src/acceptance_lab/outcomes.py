"""Compare past decisions of real consumers, and say when the sample is too small.

`python -m acceptance_lab.outcomes DIR` rebuilds DIR/report.json and DIR/report.md from
DIR/campaign.json and fails when the committed copies differ. `--write` replaces them.
`--sources CHECKOUTS` also looks up every quoted citation in local Git checkouts.

Every result is advice about this package's event contract. Nothing here reads or
changes a production setting, and an unknown burden is reported, never estimated.
"""

from __future__ import annotations

import argparse
import datetime
import json
import math
import re
import subprocess
from pathlib import Path
from statistics import median
from typing import Any

from acceptance_lab.util import load_json, write_text

SCHEMA = "acceptance-lab/outcome-campaign/v1"
BURDENS = ("rework", "review_minutes", "operator_minutes")
MAX_MARGIN = 0.10
MIN_BENEFIT = 0.10
TRUST = (
    "Each consumer entry holds its own observations. The same numbers under two names are refused, also when reordered or with renamed units or costs. Copies with altered numbers are not detected.",
    "Excluded units are listed with their reasons but do not change the advice, however many there are and even if the reason is that the candidate failed. A unit left out without a word is not detected.",
    "Burden is shown and must be known, but it is not weighed against the benefit. The owner has to judge that.",
)
NO_POLICY = "This report changes no policy. Adopting anything in it is an owner's decision."


def _keys(value: Any, where: str, *names: str) -> None:
    if not isinstance(value, dict) or set(value) != set(names):
        raise ValueError(f"{where}: expected exactly the keys {sorted(names)}")


def _number(value: Any, where: str) -> None:
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ValueError(f"{where}: expected a non-negative number")


def loss_bound(losses: int, n: int) -> float:
    """Exact one-sided 95% upper bound on a loss rate, from `losses` in `n`."""
    if losses >= n:
        return 1.0
    low, high = 0.0, 1.0
    for _ in range(60):
        p = (low + high) / 2
        # Logarithms, because the factors leave the range of a float in large samples.
        at_most = math.fsum(
            math.exp(
                math.lgamma(n + 1) - math.lgamma(k + 1) - math.lgamma(n - k + 1)
                + k * math.log(p) + (n - k) * math.log1p(-p)
            )
            for k in range(losses + 1)
        )
        low, high = (p, high) if at_most > 0.05 else (low, p)
    return high


def smallest_sample(margin: float) -> int:
    """Fewest units that, with no loss at all, put the bound at or under `margin`."""
    n = 1
    while loss_bound(0, n) > margin:
        n += 1
    return n


def _text(value: Any, where: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{where}: expected text")


def _objects(value: Any, where: str) -> None:
    if not isinstance(value, list) or not value or not all(isinstance(v, dict) for v in value):
        raise ValueError(f"{where}: expected a non-empty list of objects")


def _source(source: Any, where: str) -> None:
    _keys(source, where, "repository", "commit", "path", "quotes")
    if not re.fullmatch(r"[0-9a-f]{40}", str(source["commit"])):
        raise ValueError(f"{where}: cite a full commit")
    for name in ("repository", "path"):
        _text(source[name], f"{where}.{name}")
    quotes = source["quotes"]
    if not isinstance(quotes, list) or not quotes or not all(isinstance(q, str) and len(q.strip()) > 9 for q in quotes):
        raise ValueError(f"{where}: quote what the source shows")


def _validate_units(consumer: dict[str, Any], where: str) -> None:
    units, excluded = consumer["units"], consumer["excluded"]
    _objects(units, f"{where}.units")
    if not isinstance(excluded, list):
        raise ValueError(f"{where}.excluded: expected a list, empty if nothing was left out")
    for item in excluded:
        _keys(item, f"{where}.excluded", "id", "reason")
        _text(item["reason"], f"{where}.excluded.reason")
    for unit in units:
        _keys(unit, f"{where}.units", "id", "reference", "candidate")
    ids = [item["id"] for item in (*units, *excluded)]
    for value in ids:
        _text(value, f"{where}.units.id")
    if len(set(ids)) != len(ids):
        raise ValueError(f"{where}.units: expected distinct units, each used or excluded")
    if type(consumer["independent_units"]) is not int or not 1 <= consumer["independent_units"] <= len(units):
        raise ValueError(f"{where}.independent_units: expected 1 to {len(units)}")
    names = None
    for unit in units:
        for arm in ("reference", "candidate"):
            here = f"{where}.{unit['id']}.{arm}"
            _keys(unit[arm], here, "met", "measures")
            measures = unit[arm]["measures"]
            if type(unit[arm]["met"]) is not bool or not isinstance(measures, dict):
                raise ValueError(f"{here}: incomplete observation")
            names = set(measures) if names is None else names
            if set(measures) != names:
                raise ValueError(f"{here}: expected the same measures in every unit")
            for name, value in measures.items():
                _number(value, f"{here}.{name}")


def _observations(consumer: dict[str, Any]) -> list[Any]:
    """The numbers alone, compared by value, without the order or names of units and costs."""
    return sorted(
        [(unit[arm]["met"], sorted(unit[arm]["measures"].values())) for arm in ("reference", "candidate")]
        for unit in consumer["units"]
    )


def validate(document: dict[str, Any]) -> None:
    _keys(document, "campaign", "schema_version", "id", "declared", "consumers", "private_runs")
    if document["schema_version"] != SCHEMA:
        raise ValueError("campaign: unknown schema_version")
    _text(document["id"], "campaign.id")
    if type(document["private_runs"]) is not int or document["private_runs"] < 0:
        raise ValueError("private_runs: expected a count")
    declared = document["declared"]
    _keys(declared, "declared", "on", "margin", "minimum_units", "results_known")
    _text(declared["on"], "declared.on")
    datetime.date.fromisoformat(declared["on"])
    if type(declared["results_known"]) is not bool:
        raise ValueError("declared.results_known: expected true or false")
    _number(declared["margin"], "declared.margin")
    if not 0.001 <= declared["margin"] <= MAX_MARGIN:
        raise ValueError(f"declared.margin: expected 0.001 to {MAX_MARGIN}")
    if declared["minimum_units"] != smallest_sample(declared["margin"]):
        raise ValueError(f"declared.minimum_units: the margin needs {smallest_sample(declared['margin'])}")
    consumers = document["consumers"]
    _objects(consumers, "consumers")
    for consumer in consumers:
        _text(consumer.get("consumer"), "consumer")
        where = consumer["consumer"]
        _keys(
            consumer, where, "consumer", "question", "method", "arms", "requirement", "independent_units",
            "unit_meaning", "units", "excluded", "burden", "shared_events", "decision_taken", "limits", "sources",
        )
        for name in ("question", "method", "requirement", "unit_meaning", "decision_taken"):
            _text(consumer[name], f"{where}.{name}")
        _keys(consumer["arms"], f"{where}.arms", "reference", "candidate")
        for name, value in consumer["arms"].items():
            _text(value, f"{where}.arms.{name}")
        _keys(consumer["shared_events"], f"{where}.shared_events", "used", "basis")
        _text(consumer["shared_events"]["basis"], f"{where}.shared_events.basis")
        if type(consumer["shared_events"]["used"]) is not bool:
            raise ValueError(f"{where}.shared_events.used: expected true or false")
        _keys(consumer["burden"], f"{where}.burden", *BURDENS)
        for name, value in consumer["burden"].items():
            if value is not None:
                _number(value, f"{where}.burden.{name}")
        if not isinstance(consumer["limits"], list) or not consumer["limits"]:
            raise ValueError(f"{where}.limits: expected a list of text")
        for limit in consumer["limits"]:
            _text(limit, f"{where}.limits")
        _validate_units(consumer, where)
        _objects(consumer["sources"], f"{where}.sources")
        for index, source in enumerate(consumer["sources"]):
            _source(source, f"{where}.sources[{index}]")
    if len({c["consumer"].strip().casefold() for c in consumers}) != len(consumers):
        raise ValueError("consumers: one entry per consumer")
    observations = [_observations(c) for c in consumers]
    if any(o in observations[:i] for i, o in enumerate(observations)):
        raise ValueError("consumers: two entries hold the same observations")


def _consumer(consumer: dict[str, Any], declared: dict[str, Any]) -> dict[str, Any]:
    units, n = consumer["units"], consumer["independent_units"]
    lost = sum(u["reference"]["met"] and not u["candidate"]["met"] for u in units)
    gained = sum(u["candidate"]["met"] and not u["reference"]["met"] for u in units)
    # A rate needs independent units; repeats of one decision do not add any. Only a
    # unit the reference met can be lost, so the others say nothing about losses.
    independent = n == len(units)
    usable = sum(u["reference"]["met"] for u in units) if independent else n
    bound = loss_bound(lost, usable) if independent and usable else None
    if bound is None or usable < declared["minimum_units"]:
        status = "inconclusive"
    else:
        status = "no-material-loss" if bound <= declared["margin"] else "loss-not-excluded"
    measures = {}
    for name in units[0]["reference"]["measures"]:
        pairs = [(u["reference"]["measures"][name], u["candidate"]["measures"][name]) for u in units]
        measures[name] = {
            "reference_median": median(r for r, _ in pairs),
            "candidate_median": median(c for _, c in pairs),
            "reference_total": round(sum(r for r, _ in pairs), 6),
            "candidate_total": round(sum(c for _, c in pairs), 6),
            "candidate_lower": sum(c < r for r, c in pairs),
            "candidate_higher": sum(c > r for r, c in pairs),
            "equal": sum(c == r for r, c in pairs),
        }
    unknown = [name for name in BURDENS if consumer["burden"][name] is None]
    # Every measure is a cost. If any got worse, in the middle or in total, the result
    # is mixed, and a mixed result is not an improvement. With no cost recorded, nobody
    # can tell whether it is mixed. A cost that is zero everywhere is not a recorded cost.
    recorded = [
        m for name, m in measures.items()
        if any(u[arm]["measures"][name] for u in units for arm in ("reference", "candidate"))
    ]
    pairs = [[(m[f"reference_{k}"], m[f"candidate_{k}"]) for k in ("median", "total")] for m in recorded]
    no_worse = bool(pairs) and all(c <= r for costs in pairs for r, c in costs)
    cheaper = any(all(r > 0 and (r - c) / r >= MIN_BENEFIT for r, c in costs) for costs in pairs)
    improved = no_worse and (cheaper or (gained - lost) / len(units) >= MIN_BENEFIT)
    return {
        **{k: consumer[k] for k in ("consumer", "question", "method", "arms", "requirement", "unit_meaning")},
        "status": status,
        "independent_units": n,
        "usable_units": usable if independent else None,
        "excluded": consumer["excluded"],
        "minimum_units": declared["minimum_units"],
        "units": len(units),
        "met": {arm: sum(u[arm]["met"] for u in units) for arm in ("reference", "candidate")},
        "gained": gained,
        "lost": lost,
        "loss_rate_upper_95": None if bound is None else round(bound, 3),
        "measures": measures,
        "burden": consumer["burden"],
        "unknown_burden": unknown,
        "decision_value_shown": status == "no-material-loss" and improved,
        "burden_measured": not unknown,
        "uses_shared_events": consumer["shared_events"]["used"],
        **{k: consumer[k] for k in ("decision_taken", "limits")},
        "shared_events_basis": consumer["shared_events"]["basis"],
    }


def _shortage(c: dict[str, Any]) -> str:
    if c["independent_units"] < c["minimum_units"]:
        return f"{c['independent_units']} of {c['minimum_units']} independent units"
    if c["usable_units"] is None:
        return f"{c['units']} units are not all independent, so they support no rate"
    return f"{c['usable_units']} of {c['minimum_units']} units that the reference met"


def _sample_rule(declared: dict[str, Any]) -> str:
    known = "after the results were known" if declared["results_known"] else "before any result was known"
    return (
        f"at least {declared['minimum_units']} independent units, the fewest that can rule out a loss rate above "
        f"{declared['margin'] * 100:.4g}% with 95% confidence when nothing is lost. The rate is a choice, not a derived "
        f"value. It was set on {declared['on']}, {known}."
    )


def _private(count: int) -> str:
    noun, verb = ("A recorded run", "was") if count == 1 else (f"{count} recorded runs", "were")
    return (
        f"{noun} in a private repository, which readers cannot check, {verb} also examined. "
        "The verdict is inconclusive. It never counts towards the consumers needed."
    )


def build_report(document: dict[str, Any]) -> dict[str, Any]:
    validate(document)
    consumers = [_consumer(c, document["declared"]) for c in document["consumers"]]
    ready = [c for c in consumers if c["decision_value_shown"] and c["burden_measured"]]
    using = [c for c in ready if c["uses_shared_events"]]
    if len(ready) < 2:
        advice = "inconclusive"
    else:
        advice = "adopt" if len(using) >= 2 else "retain"
    reasons = []
    for c in consumers:
        if c["status"] == "inconclusive":
            reasons.append(f"{c['consumer']}: {_shortage(c)}")
        elif not c["decision_value_shown"]:
            reasons.append(f"{c['consumer']}: no decision value shown ({c['status']})")
        if c["unknown_burden"]:
            reasons.append(f"{c['consumer']}: unknown {', '.join(c['unknown_burden']).replace('_', ' ')}")
        if not c["uses_shared_events"]:
            reasons.append(f"{c['consumer']}: does not use the shared event contract")
    return {
        "campaign": document["id"],
        "declared": document["declared"],
        "sample_rule": _sample_rule(document["declared"]),
        "consumers": consumers,
        "private_runs": {
            "count": document["private_runs"],
            "counted_as_ready": 0,
            "note": _private(document["private_runs"]) if document["private_runs"] else None,
        },
        "extraction": {"advice": advice, "consumers_ready": len(ready), "consumers_needed": 2, "reasons": reasons},
        "policy_effect": "none",
        "notice": NO_POLICY,
        "trusted_not_checked": list(TRUST),
    }


def _show(value: Any) -> str:
    return "unknown" if value is None else f"{value:.10g}" if isinstance(value, float) else str(value)


def markdown(report: dict[str, Any]) -> str:
    extraction = report["extraction"]
    lines = [
        f"# Outcome campaign {report['campaign']}", "",
        f"**Moving the event contract into a shared component: {extraction['advice']}.** "
        f"{extraction['consumers_ready']} of {extraction['consumers_needed']} needed consumers show "
        "decision value and measured burden.", "",
        *(f"- {reason}" for reason in extraction["reasons"]), "", report["notice"], "",
        f"Sample rule: {report['sample_rule']}", "",
        f"A benefit counts only if no recorded cost rises and either one cost falls by {MIN_BENEFIT:.0%} or more, "
        f"or {MIN_BENEFIT:.0%} more units meet the requirement. With no recorded cost, or only costs that are zero everywhere, no benefit counts.", "",
    ]
    if report["private_runs"]["note"]:
        lines += [report["private_runs"]["note"], ""]
    for c in report["consumers"]:
        bound = "not computed, because these units cannot support a rate" if c["loss_rate_upper_95"] is None else f"{c['loss_rate_upper_95']:.1%}"
        lines += [
            f"## {c['consumer']}: {c['status']}", "", c["question"], "",
            f"- Method: {c['method']}",
            f"- Reference: {c['arms']['reference']}. Candidate: {c['arms']['candidate']}.",
            f"- Independent units: {c['independent_units']} (minimum {c['minimum_units']}). {c['unit_meaning']}",
            f"- Requirement: {c['requirement']} Met by the reference in {c['met']['reference']} of {c['units']}, "
            f"by the candidate in {c['met']['candidate']} of {c['units']}; {c['gained']} gained, {c['lost']} lost.",
            f"- Upper 95% bound on the rate of lost units: {bound}.",
            "- Excluded units: " + ("; ".join(f"{e['id']}: {e['reason']}" for e in c["excluded"]) or "none declared") + ".",
            "- Burden: " + ", ".join(f"{k.replace('_', ' ')} {_show(c['burden'][k])}" for k in BURDENS) + ".",
            f"- Shared events: {c['shared_events_basis']}",
            f"- Decision already taken: {c['decision_taken']}", "",
        ]
        if c["measures"]:
            lines += [
                "| Cost | Reference median | Candidate median | Reference total | Candidate total | Candidate lower / equal / higher |",
                "| --- | ---: | ---: | ---: | ---: | ---: |",
                *(
                    f"| {name.replace('_', ' ')} | {_show(m['reference_median'])} | {_show(m['candidate_median'])} | "
                    f"{_show(m['reference_total'])} | {_show(m['candidate_total'])} | "
                    f"{m['candidate_lower']} / {m['equal']} / {m['candidate_higher']} |"
                    for name, m in c["measures"].items()
                ), "",
            ]
        lines += [*(f"- {limit}" for limit in c["limits"]), ""]
    lines += ["## Trusted, not checked", "", *(f"- {item}" for item in report["trusted_not_checked"])]
    return "\n".join(lines).rstrip() + "\n"


def check_sources(document: dict[str, Any], checkouts: Path) -> int:
    """Find every quote in the cited file at the cited commit. Returns the quote count."""
    count = 0
    for consumer in document["consumers"]:
        for source in consumer["sources"]:
            checkout = checkouts / source["repository"].rsplit("/", 1)[-1]
            text = subprocess.run(
                ["git", "-C", str(checkout), "show", f"{source['commit']}:{source['path']}"],
                check=True, capture_output=True, text=True,
            ).stdout
            for quote in source["quotes"]:
                if quote not in text:
                    raise ValueError(f"{source['path']} at {source['commit'][:9]} does not contain: {quote}")
                count += 1
    return count


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m acceptance_lab.outcomes")
    parser.add_argument("directory", type=Path)
    parser.add_argument("--write", action="store_true")
    parser.add_argument("--sources", type=Path, metavar="CHECKOUTS")
    args = parser.parse_args(argv)
    try:
        document = load_json(args.directory / "campaign.json")
        report = build_report(document)
        if args.sources:
            print(f"found {check_sources(document, args.sources)} quotes")
    except (ValueError, subprocess.CalledProcessError) as exc:
        raise SystemExit(f"refused: {exc}") from exc
    for name, content in (
        ("report.json", json.dumps(report, indent=2, ensure_ascii=False) + "\n"),
        ("report.md", markdown(report)),
    ):
        path = args.directory / name
        if args.write:
            write_text(path, content)
        elif not path.is_file() or path.read_text(encoding="utf-8") != content:
            raise SystemExit(f"stale: {path}. Rebuild it with --write.")
    print(f"{report['campaign']}: extraction {report['extraction']['advice']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
