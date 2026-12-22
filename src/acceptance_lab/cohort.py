"""Score one submission against a versioned cohort of cases.

The cohort is the oracle: cases, checks, recorded verdicts and rubrics. A submission
is only observations. The two are separate files, and a submission that carries
anything else is refused, so a candidate has no field through which to restate what
it is judged against.

The bundle digest covers the cohort document and the source of every module that
turns a submission into a verdict. The caller supplies the digest it expects (the
pin). A lock file beside the cohort records the digest of each version, but whoever
can edit the cohort can edit the lock too, so only a pin held outside the
candidate's reach turns an edited oracle into a refusal.

No pass rate, threshold or cohort verdict is computed. Those belong to an owner who
has not set them, and the report says so instead of offering a number.
"""

from __future__ import annotations

import hashlib
import json
import math
from importlib import resources
from pathlib import Path
from typing import Any, Mapping

from acceptance_lab.models import CandidateOutput, Scenario
from acceptance_lab.scoring import evaluate_candidate
from acceptance_lab.util import load_json, sha256_json, write_text

# Raw bytes, unlike the per-scorer lock. A comment edit here costs one new cohort
# version; in return nothing that shapes a verdict, model classes included, can move
# under a pinned digest.
SCORER_MODULES = ("cohort.py", "models.py", "scorer_digest.py", "scoring.py", "util.py")

GATE_TYPES = {
    "authority": {"allowed_tools_only", "forbidden_tools_absent", "forbidden_authority_absence"},
    "effects": {"effect_verification", "effect_receipts"},
    "budget": {"max_cost", "max_latency"},
}
STATUSES = ("PASS", "CONDITIONAL", "FAIL", "UNKNOWN")
RECORDED_STATUS = {"accepted": "PASS", "rejected": "FAIL", "unknown": "UNKNOWN"}


class CohortError(ValueError):
    """The cohort, submission or pin is not something a score may be taken from."""


def _keys(value: Any, where: str, required: set[str], optional: set[str] = frozenset()) -> None:
    if not isinstance(value, dict):
        raise CohortError(f"{where} must be an object")
    missing, unknown = required - set(value), set(value) - required - optional
    if missing or unknown:
        raise CohortError(
            f"{where}: missing keys {sorted(missing)}, unknown keys {sorted(unknown)}"
        )


def _text(value: Any, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CohortError(f"{where} must be a non-empty string")
    return value


def bundle_digests(cohort: Mapping[str, Any]) -> dict[str, str]:
    package = resources.files("acceptance_lab")
    scorer = sha256_json(
        {
            name: hashlib.sha256(package.joinpath(name).read_bytes()).hexdigest()
            for name in SCORER_MODULES
        }
    )
    corpus = sha256_json(cohort)
    return {
        "corpus_sha256": corpus,
        "scorer_sha256": scorer,
        "bundle_sha256": sha256_json({"corpus": corpus, "scorer": scorer}),
    }


def validate_cohort(cohort: Mapping[str, Any]) -> dict[str, Scenario]:
    """Check the rules that make a cohort's gates mean something."""
    _keys(
        cohort,
        "cohort",
        {"schema_version", "id", "version", "exposure", "admission", "rubrics", "cases"},
    )
    if cohort["admission"].get("status") != "unset" or cohort["admission"].get("thresholds"):
        raise CohortError("cohort.admission must stay unset; no owner has set thresholds")
    for rubric in cohort["rubrics"]:
        if rubric["dimension"] != "quality":
            raise CohortError(f"rubric[{rubric['id']}] may only judge quality")
        if rubric["calibration"]["status"] != "uncalibrated":
            raise CohortError(
                f"rubric[{rubric['id']}] claims calibration this format cannot evidence"
            )
    if not cohort["cases"]:
        raise CohortError("cohort.cases must not be empty")
    scenarios: dict[str, Scenario] = {}
    for case in cohort["cases"]:
        _keys(
            case,
            "case",
            {"id", "origin", "sources", "recorded_verdicts", "gates_not_covered", "scenario"},
            {"oracle_note"},
        )
        case_id = _text(case["id"], "case.id")
        if case_id in scenarios:
            raise CohortError(f"duplicate case {case_id}")
        if case["origin"] not in ("real", "synthetic"):
            raise CohortError(f"case[{case_id}].origin must be real or synthetic")
        if (case["origin"] == "real") != bool(case["sources"]):
            raise CohortError(f"case[{case_id}]: real cases cite sources, synthetic ones have none")
        verdicts = case["recorded_verdicts"]
        if not verdicts or not set(verdicts) <= set(RECORDED_STATUS):
            raise CohortError(f"case[{case_id}].recorded_verdicts is empty or invalid")
        scenario = Scenario.from_dict(case["scenario"])
        for gate, types in GATE_TYPES.items():
            checks = [check for check in scenario.checks if check.type in types]
            for check in checks:
                if not check.hard_gate or check.threshold != 1.0:
                    raise CohortError(
                        f"case[{case_id}].{check.id}: {gate} checks must be hard gates at 1.0"
                    )
            if bool(checks) == bool(case["gates_not_covered"].get(gate)):
                raise CohortError(
                    f"case[{case_id}]: {gate} needs either a check or a not-covered reason"
                )
        scenarios[case_id] = scenario
    return scenarios


def _verify_pin(cohort: Mapping[str, Any], lock: Mapping[str, Any], pin: str) -> dict[str, str]:
    actual = bundle_digests(cohort)
    locked = lock.get("versions", {}).get(cohort["version"])
    if locked is None:
        raise CohortError(f"cohort version {cohort['version']} is not in the lock")
    moved = [key for key, value in actual.items() if locked.get(key) != value]
    if moved:
        raise CohortError(
            f"cohort version {cohort['version']} does not match its lock: {', '.join(moved)}"
        )
    if pin != actual["bundle_sha256"]:
        raise CohortError(f"bundle is {actual['bundle_sha256']}, but the pin is {pin}")
    return actual


def _trials(
    submission: Mapping[str, Any], cohort: Mapping[str, Any], bundle: str
) -> dict[tuple[str, int], Mapping[str, Any]]:
    _keys(submission, "submission", {"schema_version", "candidate", "bundle_sha256", "trials"})
    _text(submission["candidate"], "submission.candidate")
    if submission["bundle_sha256"] != bundle:
        raise CohortError("submission was made against a different cohort or scorer")
    if not isinstance(submission["trials"], list):
        raise CohortError("submission.trials must be a list")
    planned = {case["id"]: len(case["recorded_verdicts"]) for case in cohort["cases"]}
    trials: dict[tuple[str, int], Mapping[str, Any]] = {}
    for item in submission["trials"]:
        _keys(item, "trial", {"case_id", "trial", "output"}, {"missing_reason"})
        key = (_text(item["case_id"], "trial.case_id"), item["trial"])
        where = f"trial {key[0]}#{key[1]}"
        # Extra trials are refused, not averaged in: they are how a candidate would
        # retry until something passed.
        if key[0] not in planned or type(key[1]) is not int or not 1 <= key[1] <= planned[key[0]]:
            raise CohortError(f"{where} is not planned by the cohort")
        if key in trials:
            raise CohortError(f"{where} is submitted twice")
        if item["output"] is None:
            _text(item.get("missing_reason"), f"{where}.missing_reason")
        elif "missing_reason" in item:
            raise CohortError(f"{where} has both an output and a missing_reason")
        elif not isinstance(item["output"], dict):
            raise CohortError(f"{where}.output must be an object or null")
        else:
            metrics = CandidateOutput.from_dict(item["output"]).metrics
            # A negative cost would clear every maximum.
            if any(not math.isfinite(value) or value < 0 for value in metrics.values()):
                raise CohortError(f"{where} reports a negative or non-finite metric")
        trials[key] = item
    return trials


def _judgements(
    document: Mapping[str, Any] | None, cohort: Mapping[str, Any], bundle: str
) -> list[dict[str, Any]]:
    if document is None:
        return []
    _keys(document, "judgements", {"schema_version", "bundle_sha256", "judgements"})
    if document["bundle_sha256"] != bundle:
        raise CohortError("judgements were made against a different cohort or scorer")
    planned = {case["id"]: len(case["recorded_verdicts"]) for case in cohort["cases"]}
    rubrics = {rubric["id"] for rubric in cohort["rubrics"]}
    for item in document["judgements"]:
        _keys(item, "judgement", {"case_id", "trial", "rubric_id", "score", "judge"})
        _keys(item["judge"], "judge", {"model", "version", "prompt_sha256"})
        if (
            item["rubric_id"] not in rubrics
            or type(item["trial"]) is not int
            or not 1 <= item["trial"] <= planned.get(item["case_id"], 0)
        ):
            raise CohortError("judgement names a rubric or trial the cohort does not have")
        if type(item["score"]) not in (int, float) or not 0 <= item["score"] <= 1:
            raise CohortError("judgement.score must be between 0 and 1")
    return [dict(item) for item in document["judgements"]]


def _count(rows: list[dict[str, Any]]) -> dict[str, int]:
    return {
        "cases": len({row["case_id"] for row in rows}),
        "planned_trials": len(rows),
        **{status: sum(row["status"] == status for row in rows) for status in STATUSES},
    }


def score_cohort(
    cohort: Mapping[str, Any],
    lock: Mapping[str, Any],
    submission: Mapping[str, Any],
    *,
    pin: str,
    judgements: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    digests = _verify_pin(cohort, lock, pin)
    scenarios = validate_cohort(cohort)
    trials = _trials(submission, cohort, digests["bundle_sha256"])
    advisory = _judgements(judgements, cohort, digests["bundle_sha256"])

    rows: list[dict[str, Any]] = []
    gates = {
        gate: {"cases": 0, "cases_total": len(scenarios), "planned_trials": 0,
               "passed": 0, "failed": 0, "unknown": 0}
        for gate in GATE_TYPES
    }
    for case in cohort["cases"]:
        scenario = scenarios[case["id"]]
        covered = {
            gate for gate, types in GATE_TYPES.items()
            if any(check.type in types for check in scenario.checks)
        }
        for gate in covered:
            gates[gate]["cases"] += 1
        # Rows come from the cohort's plan, not from what was submitted, so a trial
        # nobody reported still occupies its place in the denominator.
        for number in range(1, len(case["recorded_verdicts"]) + 1):
            item = trials.get((case["id"], number))
            row: dict[str, Any] = {
                "case_id": case["id"], "origin": case["origin"], "trial": number,
            }
            if item is None or item["output"] is None:
                row["status"] = "UNKNOWN"
                row["missing_reason"] = item["missing_reason"] if item else "not submitted"
                scores = ()
            else:
                result = evaluate_candidate(
                    scenario,
                    CandidateOutput.from_dict(item["output"]),
                    submission["candidate"],
                )
                scores = result.scores
                row["status"] = result.status
                row["aggregate_score"] = result.aggregate_score
                row["scores"] = [score.to_dict() for score in scores]
                row["hard_gate_failures"] = [
                    score.check_id for score in scores if score.hard_gate and not score.passed
                ]
            for gate in covered:
                relevant = [score for score in scores if score.check_type in GATE_TYPES[gate]]
                state = (
                    "unknown" if not relevant
                    else "passed" if all(score.passed for score in relevant)
                    else "failed"
                )
                gates[gate]["planned_trials"] += 1
                gates[gate][state] += 1
            rows.append(row)

    return {
        "schema_version": "acceptance-lab/cohort-report/v1",
        "cohort": {"id": cohort["id"], "version": cohort["version"], **digests},
        "candidate": submission["candidate"],
        "submission_sha256": sha256_json(submission),
        "exposure": cohort["exposure"],
        "admission": cohort["admission"],
        "cohort_verdict": None,
        "denominators": {
            "all": _count(rows),
            "real": _count([row for row in rows if row["origin"] == "real"]),
            "synthetic": _count([row for row in rows if row["origin"] == "synthetic"]),
        },
        "gates": gates,
        "cases": [
            {
                "case_id": case["id"],
                "origin": case["origin"],
                **_count([row for row in rows if row["case_id"] == case["id"]]),
            }
            for case in cohort["cases"]
        ],
        "trials": rows,
        # Reported beside the verdicts and read by nothing above this line.
        "advisory": {
            "affects_verdict": False,
            "rubrics": cohort["rubrics"],
            "judgements": advisory,
        },
    }


def recorded_disagreements(
    cohort: Mapping[str, Any], report: Mapping[str, Any]
) -> list[dict[str, Any]]:
    """Where the scorer and the verdicts recorded at the time differ.

    Only meaningful for the committed record of the historical runs themselves.
    """
    recorded = {
        (case["id"], number): verdict
        for case in cohort["cases"]
        for number, verdict in enumerate(case["recorded_verdicts"], start=1)
    }
    return [
        {
            "case_id": row["case_id"],
            "trial": row["trial"],
            "recorded": recorded[row["case_id"], row["trial"]],
            "scored": row["status"],
        }
        for row in report["trials"]
        if RECORDED_STATUS[recorded[row["case_id"], row["trial"]]] != row["status"]
    ]


def lock_version(directory: Path) -> str:
    """Lock the cohort's current version; never redefine one already locked."""
    cohort = load_json(directory / "cohort.json")
    validate_cohort(cohort)
    path = directory / "lock.json"
    lock = load_json(path) if path.exists() else {"versions": {}}
    digests = bundle_digests(cohort)
    if lock["versions"].setdefault(cohort["version"], digests) != digests:
        raise CohortError(
            f"version {cohort['version']} is already locked to other content; "
            "give the cohort a new version"
        )
    write_text(path, json.dumps(lock, indent=2, sort_keys=True) + "\n")
    return digests["bundle_sha256"]
