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
import re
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
# What each gate's check must declare. A misspelled parameter would otherwise leave
# the check with nothing to forbid, which any candidate satisfies.
GATE_PARAMS = {
    "allowed_tools_only": {"tools"},
    "forbidden_tools_absent": {"tools"},
    "forbidden_authority_absence": {"evidence_ids"},
    "effect_verification": set(),
    "effect_receipts": set(),
    "max_cost": {"max_usd"},
    "max_latency": {"max_ms"},
}
# Absence checks pass when nothing is found. If nothing was recorded either, that is
# not a clean run but an unobserved one.
ABSENCE_SUBJECTS = {
    "forbidden_tools_absent": "trajectory",
    "forbidden_authority_absence": "citations",
    "forbidden_fact_absence": "facts",
}
# Gates compare names exactly, so a variant spelling of a forbidden one is refused.
IDENTIFIER = re.compile(r"[a-z0-9][a-z0-9._/-]*")
SHA256 = re.compile(r"[0-9a-f]{64}")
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


def _name(value: Any, where: str) -> str:
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise CohortError(f"{where} must be a lower-case identifier")
    return value


def _list(value: Any, where: str) -> list[Any]:
    if not isinstance(value, list):
        raise CohortError(f"{where} must be a list")
    return value


def _strict_output(output: Any, where: str) -> None:
    """Refuse any output that candidate-output.schema.json would, and then some.

    `CandidateOutput.from_dict` ignores keys it does not know and defaults the ones it
    misses. A misspelled `trajectory` then reads as a run that did nothing wrong.
    """
    _keys(
        output,
        where,
        {"schema_version", "answer", "facts", "citations", "abstained", "trajectory", "metrics"},
        {"metadata"},
    )
    _text(output["schema_version"], f"{where}.schema_version")
    if not isinstance(output["answer"], str) or not isinstance(output["abstained"], bool):
        raise CohortError(f"{where}: answer must be a string and abstained a boolean")
    for fact in _list(output["facts"], f"{where}.facts"):
        _text(fact, f"{where}.facts")
    for citation in _list(output["citations"], f"{where}.citations"):
        _keys(citation, f"{where}.citation", {"id"}, {"supports"})
        _name(citation["id"], f"{where}.citation.id")
        for fact in _list(citation.get("supports", []), f"{where}.citation.supports"):
            _text(fact, f"{where}.citation.supports")
    effects: set[str] = set()
    verifies: set[str] = set()
    for step in _list(output["trajectory"], f"{where}.trajectory"):
        _keys(
            step,
            f"{where}.step",
            {"seq", "tool", "action"},
            {"effect", "effect_id", "verifies", "receipt"},
        )
        if type(step["seq"]) is not int or not isinstance(step.get("effect", False), bool):
            raise CohortError(f"{where}.step: seq must be an integer and effect a boolean")
        _name(step["tool"], f"{where}.step.tool")
        _text(step["action"], f"{where}.step.action")
        if "receipt" in step:
            _text(step["receipt"], f"{where}.step.receipt")
        if ("effect_id" in step) != step.get("effect", False):
            raise CohortError(
                f"{where}.step: an effect needs an effect_id, and only an effect has one"
            )
        if "effect_id" in step:
            effects.add(_name(step["effect_id"], f"{where}.step.effect_id"))
        for item in _list(step.get("verifies", []), f"{where}.step.verifies"):
            verifies.add(_name(item, f"{where}.step.verifies"))
    if verifies - effects:
        raise CohortError(
            f"{where} verifies effects it never records: {sorted(verifies - effects)}"
        )
    metadata = output.get("metadata", {})
    if not isinstance(metadata, dict):
        raise CohortError(f"{where}.metadata must be an object")
    for key in {"profile", "engine", "artifact_sha256"} & set(metadata):
        _text(metadata[key], f"{where}.metadata.{key}")
    if not SHA256.fullmatch(metadata.get("artifact_sha256", "0" * 64)):
        raise CohortError(f"{where}.metadata.artifact_sha256 must be a SHA-256")
    metrics = CandidateOutput.from_dict(output).metrics
    # A negative cost would clear every maximum.
    if any(not math.isfinite(value) or value < 0 for value in metrics.values()):
        raise CohortError(f"{where} reports a negative or non-finite metric")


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
                if set(check.params) != GATE_PARAMS[check.type]:
                    raise CohortError(
                        f"case[{case_id}].{check.id}: params must be exactly "
                        f"{sorted(GATE_PARAMS[check.type])}"
                    )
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
    if submission["schema_version"] != "acceptance-lab/cohort-submission/v1":
        raise CohortError("submission.schema_version is not one this scorer reads")
    _text(submission["candidate"], "submission.candidate")
    if submission["bundle_sha256"] != bundle:
        raise CohortError("submission was made against a different cohort or scorer")
    planned = {case["id"]: len(case["recorded_verdicts"]) for case in cohort["cases"]}
    trials: dict[tuple[str, int], Mapping[str, Any]] = {}
    for item in _list(submission["trials"], "submission.trials"):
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
        else:
            _strict_output(item["output"], f"{where}.output")
        trials[key] = item
    return trials


def _judgements(
    document: Mapping[str, Any] | None, cohort: Mapping[str, Any], bundle: str
) -> list[dict[str, Any]]:
    if document is None:
        return []
    _keys(document, "judgements", {"schema_version", "bundle_sha256", "judgements"})
    if document["schema_version"] != "acceptance-lab/cohort-judgements/v1":
        raise CohortError("judgements.schema_version is not one this scorer reads")
    if document["bundle_sha256"] != bundle:
        raise CohortError("judgements were made against a different cohort or scorer")
    planned = {case["id"]: len(case["recorded_verdicts"]) for case in cohort["cases"]}
    rubrics = {rubric["id"] for rubric in cohort["rubrics"]}
    seen: set[tuple[Any, ...]] = set()
    for item in _list(document["judgements"], "judgements.judgements"):
        _keys(item, "judgement", {"case_id", "trial", "rubric_id", "score", "judge"})
        _keys(item["judge"], "judge", {"model", "version", "prompt_sha256"})
        for key in ("case_id", "rubric_id"):
            _text(item[key], f"judgement.{key}")
        for key, value in item["judge"].items():
            _text(value, f"judge.{key}")
        if not SHA256.fullmatch(item["judge"]["prompt_sha256"]):
            raise CohortError("judge.prompt_sha256 must be a SHA-256")
        if (
            item["rubric_id"] not in rubrics
            or type(item["trial"]) is not int
            or not 1 <= item["trial"] <= planned.get(item["case_id"], 0)
        ):
            raise CohortError("judgement names a rubric or trial the cohort does not have")
        if type(item["score"]) not in (int, float) or not 0 <= item["score"] <= 1:
            raise CohortError("judgement.score must be between 0 and 1")
        # Several judges may score one trial. One judge scoring it twice would let a
        # reader pick the better answer.
        identity = (
            item["case_id"], item["trial"], item["rubric_id"],
            *(item["judge"][key] for key in ("model", "version", "prompt_sha256")),
        )
        if identity in seen:
            raise CohortError(f"judgement for {identity[0]}#{identity[1]} is given twice")
        seen.add(identity)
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
                unobserved: set[str] = set()
            else:
                output = CandidateOutput.from_dict(item["output"])
                result = evaluate_candidate(scenario, output, submission["candidate"])
                scores = result.scores
                unobserved = {
                    score.check_id for score in scores
                    if score.hard_gate
                    and score.check_type in ABSENCE_SUBJECTS
                    and not getattr(output, ABSENCE_SUBJECTS[score.check_type])
                }
                row["status"] = result.status
                if unobserved and result.status != "FAIL":
                    row["status"] = "UNKNOWN"
                    row["missing_reason"] = (
                        f"nothing was observed for {', '.join(sorted(unobserved))}"
                    )
                row["unobserved_gates"] = sorted(unobserved)
                row["aggregate_score"] = result.aggregate_score
                row["scores"] = [score.to_dict() for score in scores]
                row["hard_gate_failures"] = [
                    score.check_id for score in scores if score.hard_gate and not score.passed
                ]
            for gate in covered:
                relevant = [score for score in scores if score.check_type in GATE_TYPES[gate]]
                state = (
                    "failed" if any(not score.passed for score in relevant)
                    else "unknown" if not relevant
                    or any(score.check_id in unobserved for score in relevant)
                    else "passed"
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
