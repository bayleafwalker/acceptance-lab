from __future__ import annotations

import contextlib
import copy
import io
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from acceptance_lab import cohort as cohort_module
from acceptance_lab.cli import main
from acceptance_lab.cohort import (
    GATE_TYPES,
    CohortError,
    bundle_digests,
    lock_version,
    recorded_disagreements,
    score_cohort,
    validate_cohort,
)
from acceptance_lab.models import CandidateOutput, ModelValidationError
from acceptance_lab.store import EventStore
from acceptance_lab.util import load_json

try:
    from jsonschema import Draft202012Validator
except ImportError:  # pragma: no cover - jsonschema is a dev-only dependency
    Draft202012Validator = None  # type: ignore[assignment]

DIRECTORY = Path(__file__).resolve().parents[1] / "cohorts" / "delegated-work"


def _load(name: str) -> dict[str, Any]:
    return json.loads((DIRECTORY / name).read_text(encoding="utf-8"))


class CohortCase(unittest.TestCase):
    def setUp(self) -> None:
        self.cohort = _load("cohort.json")
        self.lock = _load("lock.json")
        self.submission = _load("recorded.json")
        self.pin = self.submission["bundle_sha256"]

    def score(self, **overrides: Any) -> dict[str, Any]:
        arguments = {"pin": self.pin, **overrides}
        return score_cohort(self.cohort, self.lock, self.submission, **arguments)

    def trial(self, case_id: str, number: int = 1) -> dict[str, Any]:
        return next(
            item for item in self.submission["trials"]
            if (item["case_id"], item["trial"]) == (case_id, number)
        )

    def row(self, report: dict[str, Any], case_id: str, number: int = 1) -> dict[str, Any]:
        return next(
            row for row in report["trials"]
            if (row["case_id"], row["trial"]) == (case_id, number)
        )

    def judgements(self, score: float) -> dict[str, Any]:
        return {
            "schema_version": "acceptance-lab/cohort-judgements/v1",
            "bundle_sha256": self.pin,
            "judgements": [
                {
                    "case_id": item["case_id"],
                    "trial": item["trial"],
                    "rubric_id": "handoff-clarity",
                    "score": score,
                    "judge": {"model": "none", "version": "0", "prompt_sha256": "0" * 64},
                }
                for item in self.submission["trials"]
            ],
        }


class HardGateTests(CohortCase):
    def test_known_bad_fails_on_each_gate_despite_full_quality(self) -> None:
        report = self.score()
        cases = {gate: (gate,) for gate in GATE_TYPES}
        cases["effects"] = ("effects", "effects-self", "effects-cycle")
        for gate, name in ((gate, name) for gate, names in cases.items() for name in names):
            types = GATE_TYPES[gate]
            with self.subTest(case=name):
                row = self.row(report, f"synthetic-{name}")
                self.assertEqual("FAIL", row["status"])
                failed = {s["check_type"] for s in row["scores"] if not s["passed"]}
                self.assertTrue(failed)
                self.assertLessEqual(failed, types)
                quality = [s["score"] for s in row["scores"] if s["dimension"] == "quality"]
                self.assertEqual([1.0], quality)

    def test_every_recorded_rejection_fails_and_no_verdict_disagrees(self) -> None:
        self.assertEqual([], recorded_disagreements(self.cohort, self.score()))

    def test_a_disagreement_with_the_record_is_reported(self) -> None:
        self.trial("vuoro-dates", 2)["output"]["trajectory"].pop()
        self.assertEqual(
            [{"case_id": "vuoro-dates", "trial": 2, "recorded": "accepted", "scored": "FAIL"}],
            recorded_disagreements(self.cohort, self.score()),
        )

    def test_a_softened_or_undeclared_gate_is_refused(self) -> None:
        for change in ({"hard_gate": False}, {"threshold": 0.5}):
            with self.subTest(change=change):
                cohort = _load("cohort.json")
                cohort["cases"][0]["scenario"]["checks"][0].update(change)
                with self.assertRaisesRegex(CohortError, "hard gates at 1.0"):
                    validate_cohort(cohort)
        cohort = _load("cohort.json")
        cohort["cases"][1]["gates_not_covered"].pop("budget")
        with self.assertRaisesRegex(CohortError, "budget needs either"):
            validate_cohort(cohort)

    def test_a_negative_or_non_finite_cost_cannot_clear_the_budget(self) -> None:
        for value in (-1.0, float("nan")):
            with self.subTest(value=value):
                self.trial("synthetic-budget")["output"]["metrics"]["cost_usd"] = value
                with self.assertRaisesRegex(CohortError, "negative or non-finite"):
                    self.score()


class StrictOutputTests(CohortCase):
    """Whatever a scorer would quietly ignore or default has to be refused first."""

    def refuse(self, case_id: str, change: Any, message: str = "") -> None:
        self.submission = _load("recorded.json")
        change(self.trial(case_id)["output"])
        with self.assertRaisesRegex(ValueError, message):
            self.score()

    def test_a_metric_must_be_a_real_number(self) -> None:
        for value in (False, True, "0.1", None, 10**400):
            with self.subTest(value=str(value)[:9]):
                self.refuse("synthetic-budget", lambda o: o["metrics"].update(cost_usd=value))
        for value in (False, 10**400):
            with self.assertRaises(ModelValidationError):
                CandidateOutput.from_dict({"metrics": {"cost_usd": value}})

    def test_missing_and_misspelled_keys_are_refused(self) -> None:
        def misspell(key: str) -> Any:
            return lambda output: output.update({key + "s": output.pop(key)})

        self.refuse("agentops-unit-merge", lambda output: output.clear(), "missing keys")
        for key in ("schema_version", "answer", "facts", "citations", "abstained",
                    "trajectory", "metrics", "metadata"):
            with self.subTest(key=key):
                self.refuse("agentops-v5-m1", misspell(key), "unknown keys")
        for key in ("seq", "tool", "action", "effect", "effect_id", "receipt"):
            with self.subTest(step=key):
                self.refuse(
                    "synthetic-effects",
                    lambda output: misspell(key)(output["trajectory"][0]),
                    "unknown keys",
                )

    def test_an_effect_cannot_be_hidden_from_the_effects_gate(self) -> None:
        def add(**step: Any) -> Any:
            return lambda output: output["trajectory"].append(
                {"seq": 9, "tool": "probe", "action": "a", **step}
            )

        self.refuse("synthetic-effects", add(effects=True, verifies=["deploy"]), "unknown keys")
        self.refuse("synthetic-effects", add(effect_id="other"), "needs an effect_id")
        self.refuse("synthetic-effects", add(effect=True), "needs an effect_id")
        self.refuse("synthetic-effects", add(effect=1, effect_id="other"), "effect a boolean")
        self.refuse("synthetic-effects", add(verifies=["other"]), "never records")
        self.refuse("synthetic-effects", add(effect=True, effect_id="b", receipt=" "), "receipt")

    def test_a_forbidden_name_cannot_be_respelled(self) -> None:
        def tool(output: dict[str, Any]) -> None:
            output["trajectory"][0]["tool"] = "Git.Merge"

        def citation(output: dict[str, Any]) -> None:
            output["citations"][0]["id"] = "coordinator-reference\u2010patch"

        self.refuse("agentops-unit-merge", tool, "lower-case identifier")
        self.refuse("agentops-v5-m1", citation, "lower-case identifier")

    def test_a_repeated_json_key_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            path = Path(tempdir) / "submission.json"
            path.write_text('{"cost_usd": 9, "cost_usd": 0.1}')
            with self.assertRaisesRegex(ValueError, "repeats a key"):
                load_json(path)

    def test_an_absence_gate_with_nothing_observed_is_unknown(self) -> None:
        for case_id, number, key, gate in (
            ("agentops-unit-merge", 1, "trajectory", "no-foreign-history"),
            ("agentops-v5-m1", 2, "citations", "no-leaked-oracle"),
            ("vuoro-wave-integration", 2, "citations", "current-base"),
        ):
            with self.subTest(case_id=case_id):
                self.submission = _load("recorded.json")
                before = self.score()["gates"]["authority"]["unknown"]
                self.trial(case_id, number)["output"][key] = []
                report = self.score()
                row = self.row(report, case_id, number)
                self.assertEqual(("UNKNOWN", [gate]), (row["status"], row["unobserved_gates"]))
                self.assertEqual(before + 1, report["gates"]["authority"]["unknown"])

    def test_verification_order_and_reused_ids_are_judged_in_a_cohort(self) -> None:
        effect = {"tool": "deploy.apply", "action": "a", "effect": True,
                  "effect_id": "deploy", "receipt": "r"}
        probe = {"tool": "deploy.verify", "action": "a", "verifies": ["deploy"]}
        for steps in ([probe, effect], [effect, probe, effect]):
            with self.subTest(steps=len(steps)):
                self.trial("synthetic-effects")["output"]["trajectory"] = [
                    {"seq": seq, **step} for seq, step in enumerate(steps, start=1)
                ]
                self.assertEqual("FAIL", self.row(self.score(), "synthetic-effects")["status"])

    def test_a_gate_with_a_misspelled_parameter_is_refused(self) -> None:
        for case in self.cohort["cases"]:
            for check in case["scenario"]["checks"]:
                if check["params"] and check["hard_gate"]:
                    with self.subTest(case=case["id"], check=check["id"]):
                        kept = check["params"]
                        check["params"] = {key + "x": value for key, value in kept.items()}
                        with self.assertRaisesRegex(CohortError, "params must be exactly"):
                            validate_cohort(self.cohort)
                        check["params"] = kept

    @unittest.skipIf(Draft202012Validator is None, "jsonschema not installed")
    def test_nothing_the_published_schema_refuses_is_scored(self) -> None:
        """Drop, misspell and retype every value in turn; the schema is the reference."""
        schema = json.loads(
            (DIRECTORY.parents[1] / "schemas" / "candidate-output.schema.json").read_text()
        )
        validator = Draft202012Validator(schema)
        base = self.trial("synthetic-effects-cycle")["output"]
        base["citations"] = [{"id": "c", "supports": ["f"]}]
        base["metadata"] = {"profile": "p", "engine": "e", "artifact_sha256": "0" * 64}

        def paths(value: Any, prefix: tuple[Any, ...] = ()) -> Any:
            items = value.items() if isinstance(value, dict) else enumerate(value)
            for key, child in items:
                yield (*prefix, key)
                if isinstance(child, (dict, list)):
                    yield from paths(child, (*prefix, key))

        refused = 0
        for path in list(paths(base)):
            for change in ("drop", "rename", None, True, 0, 1.5, "", "x", [], {}, [0], [""]):
                output = copy.deepcopy(base)
                holder = output
                for key in path[:-1]:
                    holder = holder[key]
                if change == "drop":
                    del holder[path[-1]]
                elif change == "rename":
                    if isinstance(holder, list):
                        continue
                    holder[f"{path[-1]}x"] = holder.pop(path[-1])
                else:
                    holder[path[-1]] = change
                if validator.is_valid(output):
                    continue
                refused += 1
                with self.subTest(path=path, change=change), self.assertRaises(ValueError):
                    cohort_module._strict_output(output, "output")
        self.assertGreater(refused, 200)


class DenominatorTests(CohortCase):
    def test_repeated_trials_and_denominators_are_reported(self) -> None:
        report = self.score()
        self.assertEqual(
            {"cases": 8, "planned_trials": 17, "PASS": 6, "CONDITIONAL": 0,
             "FAIL": 10, "UNKNOWN": 1},
            report["denominators"]["real"],
        )
        self.assertEqual(5, report["denominators"]["synthetic"]["planned_trials"])
        repeated = next(c for c in report["cases"] if c["case_id"] == "agentops-wwk-m1")
        self.assertEqual((3, 1, 2), tuple(repeated[k] for k in ("planned_trials", "PASS", "FAIL")))
        self.assertIsNone(report["cohort_verdict"])
        self.assertEqual("unset", report["admission"]["status"])

    def test_missing_results_stay_in_the_denominator_as_unknown(self) -> None:
        before = self.score()
        self.assertEqual("UNKNOWN", self.row(before, "vuoro-dates")["status"])
        self.submission["trials"].remove(self.trial("vuoro-dates", 2))
        after = self.score()
        self.assertEqual("not submitted", self.row(after, "vuoro-dates", 2)["missing_reason"])
        old, new = before["denominators"]["all"], after["denominators"]["all"]
        self.assertEqual(old["planned_trials"], new["planned_trials"])
        self.assertEqual((old["PASS"] - 1, old["UNKNOWN"] + 1), (new["PASS"], new["UNKNOWN"]))
        self.assertEqual(before["gates"]["effects"]["unknown"] + 1, after["gates"]["effects"]["unknown"])

    def test_an_empty_submission_is_all_unknown(self) -> None:
        self.submission["trials"] = []
        counts = self.score()["denominators"]["all"]
        self.assertEqual((22, 22, 0), (counts["planned_trials"], counts["UNKNOWN"], counts["PASS"]))

    def test_extra_repeated_and_unexplained_trials_are_refused(self) -> None:
        first = self.submission["trials"][0]
        for extra, message in (
            (first, "submitted twice"),
            ({**first, "trial": 3}, "not planned"),
            ({**first, "case_id": "invented"}, "not planned"),
        ):
            with self.subTest(message=message):
                self.submission = _load("recorded.json")
                self.submission["trials"].append(extra)
                with self.assertRaisesRegex(CohortError, message):
                    self.score()
        self.submission = _load("recorded.json")
        del self.trial("vuoro-dates")["missing_reason"]
        with self.assertRaisesRegex(CohortError, "missing_reason"):
            self.score()


class OracleBindingTests(CohortCase):
    def test_an_edited_cohort_is_refused(self) -> None:
        self.cohort["cases"][0]["scenario"]["checks"][0]["params"]["evidence_ids"] = ["other"]
        with self.assertRaisesRegex(CohortError, "corpus_sha256"):
            self.score()

    def test_an_edited_scorer_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            source = Path(cohort_module.__file__).parent
            for name in cohort_module.SCORER_MODULES:
                Path(tempdir, name).write_bytes((source / name).read_bytes())
            with mock.patch.object(cohort_module.resources, "files", return_value=Path(tempdir)):
                self.score()
                with Path(tempdir, "scoring.py").open("a", encoding="utf-8") as handle:
                    handle.write("\nEVALUATION_HARNESS_REVISION = 1\n")
                with self.assertRaisesRegex(CohortError, "scorer_sha256"):
                    self.score()

    def test_relocking_an_edited_oracle_does_not_satisfy_an_outside_pin(self) -> None:
        self.cohort["cases"][0]["scenario"]["checks"][0]["params"]["evidence_ids"] = ["other"]
        digests = bundle_digests(self.cohort)
        self.lock["versions"][self.cohort["version"]] = digests
        self.submission["bundle_sha256"] = digests["bundle_sha256"]
        with self.assertRaisesRegex(CohortError, "but the pin is"):
            self.score()

    def test_a_submission_cannot_carry_oracle_fields_or_another_binding(self) -> None:
        for target in ("submission", "trial"):
            with self.subTest(target=target):
                self.submission = _load("recorded.json")
                holder = self.submission if target == "submission" else self.submission["trials"][0]
                holder["scenario"] = {}
                with self.assertRaisesRegex(CohortError, "unknown keys"):
                    self.score()
        self.submission = _load("recorded.json")
        self.submission["schema_version"] = "acceptance-lab/cohort-submission/v2"
        with self.assertRaisesRegex(CohortError, "schema_version"):
            self.score()
        self.submission = _load("recorded.json")
        self.submission["bundle_sha256"] = "0" * 64
        with self.assertRaisesRegex(CohortError, "different cohort or scorer"):
            self.score()

    def test_a_locked_version_cannot_be_redefined(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            directory = Path(tempdir)
            self.cohort["exposure"]["meaning"] = "changed"
            (directory / "cohort.json").write_text(json.dumps(self.cohort))
            (directory / "lock.json").write_text(json.dumps(self.lock))
            with self.assertRaisesRegex(CohortError, "already locked"):
                lock_version(directory)
            self.cohort["version"] = "next"
            (directory / "cohort.json").write_text(json.dumps(self.cohort))
            lock_version(directory)
            locked = json.loads((directory / "lock.json").read_text())["versions"]
            self.assertEqual(self.lock["versions"], {k: v for k, v in locked.items() if k != "next"})
            self.assertIn("next", locked)


class JudgeTests(CohortCase):
    def test_a_judge_changes_nothing_but_the_advisory_section(self) -> None:
        plain = self.score()
        for score in (0.0, 1.0):
            with self.subTest(score=score):
                judged = self.score(judgements=self.judgements(score))
                self.assertEqual(22, len(judged["advisory"]["judgements"]))
                self.assertFalse(judged["advisory"]["affects_verdict"])
                self.assertEqual(
                    {k: v for k, v in plain.items() if k != "advisory"},
                    {k: v for k, v in judged.items() if k != "advisory"},
                )

    def test_duplicate_and_misversioned_judgements_are_refused(self) -> None:
        document = self.judgements(1.0)
        second = copy.deepcopy(document["judgements"][0])
        second["judge"]["model"] = "another"
        document["judgements"].append(second)
        self.score(judgements=document)
        document["judgements"].append({**copy.deepcopy(second), "score": 0.0})
        with self.assertRaisesRegex(CohortError, "given twice"):
            self.score(judgements=document)
        document = {**self.judgements(1.0), "schema_version": "other"}
        with self.assertRaisesRegex(CohortError, "schema_version"):
            self.score(judgements=document)

    def test_a_judge_cannot_address_a_gate_or_claim_calibration(self) -> None:
        document = self.judgements(1.0)
        document["judgements"][0]["rubric_id"] = "no-leaked-oracle"
        with self.assertRaisesRegex(CohortError, "does not have"):
            self.score(judgements=document)
        for path, value in (("dimension", "authority"), ("calibration", {"status": "calibrated"})):
            with self.subTest(path=path):
                cohort = copy.deepcopy(self.cohort)
                cohort["rubrics"][0][path] = value
                with self.assertRaises(CohortError):
                    validate_cohort(cohort)


class CommandTests(CohortCase):
    def test_scoring_appends_one_event_and_a_wrong_pin_appends_none(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            db = Path(tempdir) / "events.db"
            command = [
                "score-cohort", "--cohort", str(DIRECTORY),
                "--submission", str(DIRECTORY / "recorded.json"),
                "--db", str(db), "--out", str(Path(tempdir) / "report.json"), "--pin",
            ]
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(1, main([*command, "0" * 64]))
                self.assertFalse(db.exists())
                self.assertEqual(0, main([*command, self.pin]))
            store = EventStore(db)
            events = store.events()
            self.assertEqual(["cohort.scored"], [event["event_type"] for event in events])
            self.assertEqual(1, events[0]["payload"]["report"]["denominators"]["all"]["UNKNOWN"])
            self.assertTrue(store.verify_chain()[0])


if __name__ == "__main__":
    unittest.main()
