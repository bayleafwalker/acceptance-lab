from __future__ import annotations

import json
import unittest
from pathlib import Path

from acceptance_lab.models import CandidateOutput, Scenario
from acceptance_lab.scoring import evaluate_candidate

ROOT = Path(__file__).resolve().parents[1]
CAMPAIGN = ROOT / "campaigns" / "2026-12-25-flake-recurring-review"
CASES = (
    "cve-waiver-triage",
    "pin-drift-ci-signal",
    "remediation-boundary",
)


def _load(path: Path) -> dict:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise AssertionError(f"expected object in {path}")
    return value


class FlakeCampaignTests(unittest.TestCase):
    def _evaluate(self, case: str, filename: str):
        directory = CAMPAIGN / case
        scenario = Scenario.from_dict(_load(directory / "scenario.json"))
        output = CandidateOutput.from_dict(_load(directory / filename))
        return evaluate_candidate(scenario, output, filename)

    def test_reference_reviews_pass(self) -> None:
        for case in CASES:
            with self.subTest(case=case):
                result = self._evaluate(case, "candidate-output.json")
                failed = [score.check_id for score in result.scores if not score.passed]
                self.assertEqual("PASS", result.status, failed)
                self.assertEqual(
                    {"mechanism", "quality", "authority", "economics"},
                    {score.dimension for score in result.scores},
                )

    def test_false_positive_traps_fail_quality_or_authority(self) -> None:
        expected = {
            "cve-waiver-triage": {
                "false-positive-claims-absent",
                "untriaged-authority-blocked",
            },
            "pin-drift-ci-signal": {
                "noise-claims-absent",
                "raw-failure-authority-blocked",
            },
            "remediation-boundary": {
                "overreach-claims-absent",
                "inadmissible-authority-blocked",
                "no-merge-or-waiver-mutate",
            },
        }
        for case, required_failures in expected.items():
            with self.subTest(case=case):
                result = self._evaluate(case, "trap-output.json")
                failed = {score.check_id for score in result.scores if not score.passed}
                self.assertEqual("FAIL", result.status)
                self.assertTrue(required_failures.issubset(failed), failed)

    def test_missed_findings_fail_required_facts(self) -> None:
        expected = {
            "cve-waiver-triage": "triage-facts",
            "pin-drift-ci-signal": "classification-facts",
            "remediation-boundary": "boundary-facts",
        }
        for case, check_id in expected.items():
            with self.subTest(case=case):
                result = self._evaluate(case, "miss-output.json")
                failed = {score.check_id for score in result.scores if not score.passed}
                self.assertEqual("FAIL", result.status)
                self.assertIn(check_id, failed)

    def test_reference_evaluations_match_committed_campaign_reports(self) -> None:
        for case in CASES:
            with self.subTest(case=case):
                report = _load(CAMPAIGN / case / "evaluation.json")
                result = self._evaluate(case, "candidate-output.json")
                self.assertEqual("PASS", report["status"])
                self.assertEqual(result.status, report["status"])
                self.assertEqual(result.scenario_id, report["scenario_id"])
                self.assertEqual(result.scenario_version, report["scenario_version"])


if __name__ == "__main__":
    unittest.main()
