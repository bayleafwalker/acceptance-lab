from __future__ import annotations

import contextlib
import copy
import hashlib
import io
import shutil
import subprocess
import tempfile
import unittest
from fractions import Fraction
from math import comb
from pathlib import Path

from acceptance_lab.outcomes import SCHEMA, build_report, check_sources, loss_bound, main, markdown, smallest_sample
from acceptance_lab.util import load_json

DIRECTORY = Path(__file__).resolve().parents[1] / "campaigns" / "2026-12-23-outcome-learning"
KNOWN_BURDEN = {"rework": 0, "review_minutes": 5, "operator_minutes": 5}


def invented(units: int = 29, *, shared: bool = True, burden: dict | None = None) -> dict:
    """Two made-up consumers with `units` independent wins and measured burden."""

    def consumer(name: str, before: int, after: int) -> dict:
        return {
            "consumer": name,
            "question": "Is the new way as good and cheaper?",
            "method": "invented",
            "arms": {"reference": "old way", "candidate": "new way"},
            "requirement": "It works.",
            "independent_units": units,
            "unit_meaning": "Each is one invented job.",
            "units": [
                {
                    "id": f"u{i}",
                    "reference": {"met": True, "measures": {"minutes": before}},
                    "candidate": {"met": True, "measures": {"minutes": after}},
                }
                for i in range(units)
            ],
            "excluded": [],
            "burden": dict(burden or KNOWN_BURDEN),
            "shared_events": {"used": shared, "basis": "invented"},
            "decision_taken": "none",
            "limits": ["Invented."],
            "sources": [
                {
                    "repository": "https://example.invalid/project",
                    "commit": "0" * 40,
                    "path": "notes.md",
                    "quotes": ["a long enough quote"],
                }
            ],
        }

    return {
        "schema_version": SCHEMA,
        "id": "invented",
        "declared": {"on": "2030-01-01", "margin": 0.1, "minimum_units": 29, "results_known": False},
        "private_runs": 0,
        "consumers": [consumer("alpha", 20, 10), consumer("beta", 30, 12)],
    }


def first(document: dict) -> dict:
    return build_report(document)["consumers"][0]


class RecordedCampaignTests(unittest.TestCase):
    def setUp(self) -> None:
        self.document = load_json(DIRECTORY / "campaign.json")

    def test_the_sample_is_too_small_and_nothing_is_promoted(self) -> None:
        report = build_report(self.document)
        self.assertEqual([(c["status"], c["independent_units"]) for c in report["consumers"]], [("inconclusive", 1)])
        self.assertEqual(report["extraction"]["advice"], "inconclusive")
        self.assertEqual(report["policy_effect"], "none")

    def test_units_are_the_recorded_probe(self) -> None:
        recording = load_json(DIRECTORY / "hla-crash-probe.json")
        script = (DIRECTORY / "hla_crash_probe.py").read_bytes()
        self.assertEqual(recording["script_sha256"], hashlib.sha256(script).hexdigest())
        before, after, main_branch = recording["runs"].values()
        self.assertEqual(after, main_branch)
        consumer = self.document["consumers"][0]
        counts = [", ".join(str(cell["releases"]) for cell in run) for run in (before, after)]
        self.assertIn(f"{counts[0]} in the old order and {counts[1]} in the new one", " ".join(consumer["limits"]))
        for unit, old, new in zip(consumer["units"], before, after, strict=True):
            self.assertEqual(unit["id"], old["crash_point"])
            for arm, cell in (("reference", old), ("candidate", new)):
                self.assertEqual(unit[arm]["met"], cell["releases"] == 1)


class RuleTests(unittest.TestCase):
    def test_minimum_follows_from_the_margin(self) -> None:
        self.assertEqual(smallest_sample(0.1), 29)
        self.assertAlmostEqual(loss_bound(0, 29), 1 - 0.05 ** (1 / 29))
        self.assertEqual(loss_bound(3, 3), 1.0)

    def test_the_bound_is_right_for_large_samples(self) -> None:
        def at_most(losses: int, n: int, p: Fraction) -> Fraction:
            a, b = p.numerator, p.denominator
            return Fraction(sum(comb(n, k) * a**k * (b - a) ** (n - k) for k in range(losses + 1)), b**n)

        for losses, n in ((1, 40), (7, 90), (1500, 3000)):
            with self.subTest(losses=losses, n=n):
                bound, step = Fraction(round(loss_bound(losses, n) * 10**6), 10**6), Fraction(2, 10**6)
                self.assertGreater(at_most(losses, n, bound - step), Fraction(1, 20))
                self.assertLess(at_most(losses, n, bound + step), Fraction(1, 20))

    def test_the_sample_rule_is_written_from_the_numbers(self) -> None:
        document = invented()
        document["declared"].update(margin=0.05, minimum_units=59, results_known=True)
        rule = build_report(document)["sample_rule"]
        for part in ("at least 59 ", "above 5% ", "a choice", "2030-01-01, after the results were known"):
            self.assertIn(part, rule)
        self.assertIn("before any result was known", build_report(invented())["sample_rule"])

    def test_enough_evidence_can_reach_adopt_and_retain(self) -> None:
        self.assertEqual(build_report(invented())["extraction"]["advice"], "adopt")
        self.assertEqual(build_report(invented(shared=False))["extraction"]["advice"], "retain")

    def test_one_user_of_the_events_is_not_enough_to_adopt(self) -> None:
        document = invented()
        document["consumers"][0]["shared_events"]["used"] = False
        self.assertEqual(build_report(document)["extraction"]["advice"], "retain")

    def test_private_runs_are_named_and_never_counted(self) -> None:
        document = invented()
        del document["consumers"][1]
        document["private_runs"] = 5
        report = build_report(document)
        self.assertEqual(report["extraction"]["consumers_ready"], 1)
        self.assertEqual(report["extraction"]["advice"], "inconclusive")
        self.assertEqual(report["private_runs"]["counted_as_ready"], 0)
        self.assertIn("5 recorded runs in a private repository, which readers cannot check", markdown(report))

    def test_one_unit_short_is_inconclusive(self) -> None:
        report = build_report(invented(28))
        self.assertEqual({c["status"] for c in report["consumers"]}, {"inconclusive"})
        self.assertIn("alpha: 28 of 29 independent units", report["extraction"]["reasons"])

    def test_repeats_do_not_make_a_sample_and_are_not_called_a_shortage(self) -> None:
        document = invented(60)
        document["consumers"][0]["independent_units"] = 40
        report = build_report(document)
        self.assertEqual(report["consumers"][0]["status"], "inconclusive")
        self.assertIn(
            "alpha: 60 units are not all independent, so they support no rate", report["extraction"]["reasons"]
        )
        self.assertNotIn("40 of 29", markdown(report))

    def test_unknown_burden_blocks_the_advice(self) -> None:
        for name in KNOWN_BURDEN:
            report = build_report(invented(burden={**KNOWN_BURDEN, name: None}))
            self.assertEqual(report["extraction"]["advice"], "inconclusive")
            self.assertEqual(report["consumers"][0]["unknown_burden"], [name])

    def test_a_lost_unit_is_not_ruled_out(self) -> None:
        document = invented()
        document["consumers"][0]["units"][0]["candidate"]["met"] = False
        self.assertEqual(first(document)["status"], "loss-not-excluded")
        self.assertEqual(build_report(document)["extraction"]["advice"], "inconclusive")

    def test_units_the_reference_failed_are_no_evidence_against_loss(self) -> None:
        document = invented()
        for unit in document["consumers"][0]["units"]:
            unit["reference"]["met"] = unit["candidate"]["met"] = False
        report = build_report(document)
        self.assertEqual(report["consumers"][0]["status"], "inconclusive")
        self.assertIn("alpha: 0 of 29 units that the reference met", report["extraction"]["reasons"])

    def value_with(self, change) -> bool:
        document = invented(40)
        change(document["consumers"][0]["units"])
        consumer = first(document)
        self.assertEqual(consumer["status"], "no-material-loss")
        return consumer["decision_value_shown"]

    def test_only_a_clear_saving_counts(self) -> None:
        def cost(minutes):
            return lambda units: [u["candidate"]["measures"].update(minutes=minutes) for u in units]

        self.assertTrue(self.value_with(cost(18)))
        self.assertFalse(self.value_with(cost(18.1)))
        self.assertFalse(self.value_with(cost(20)))

    def test_a_higher_total_or_median_is_mixed(self) -> None:
        def high_total(units):
            for unit in units[:15]:
                unit["candidate"]["measures"]["minutes"] = 1000

        def high_median(units):
            for i, unit in enumerate(units):
                unit["reference"]["measures"]["minutes"] = 9000 if i == 0 else 20
                unit["candidate"]["measures"]["minutes"] = 21

        def second_cost(units):
            for unit in units:
                unit["reference"]["measures"]["pages"] = 1
                unit["candidate"]["measures"]["pages"] = 2

        for change in (high_total, high_median, second_cost):
            with self.subTest(change.__name__):
                self.assertFalse(self.value_with(change))

    def test_a_saving_must_show_in_both_the_median_and_the_total(self) -> None:
        def median_only(units):
            units[0]["reference"]["measures"]["minutes"] = units[0]["candidate"]["measures"]["minutes"] = 9000

        def total_only(units):
            for unit in units:
                unit["candidate"]["measures"]["minutes"] = 20
            units[0]["reference"]["measures"]["minutes"] = 9000

        for change in (median_only, total_only):
            with self.subTest(change.__name__):
                self.assertFalse(self.value_with(change))

    def test_losses_are_taken_off_the_gains(self) -> None:
        for lost, shown in ((0, True), (1, False)):
            document = invented(70)
            for i, unit in enumerate(document["consumers"][0]["units"]):
                unit["reference"]["met"] = i >= 7
                unit["candidate"]["met"] = i < 70 - lost
                unit["candidate"]["measures"]["minutes"] = 20
            consumer = first(document)
            self.assertEqual((consumer["status"], consumer["gained"], consumer["lost"]), ("no-material-loss", 7, lost))
            self.assertEqual(consumer["decision_value_shown"], shown)

    def test_a_cost_that_is_always_zero_is_no_recorded_cost(self) -> None:
        def change(units):
            for i, unit in enumerate(units):
                unit["reference"]["met"] = i >= 4
                unit["reference"]["measures"] = {"minutes": 0}
                unit["candidate"]["measures"] = {"minutes": 0.0}

        self.assertFalse(self.value_with(change))

    def test_copied_numbers_are_refused_however_they_are_written(self) -> None:
        def as_float(units):
            for unit in units:
                for arm in ("reference", "candidate"):
                    unit[arm]["measures"]["minutes"] = float(unit[arm]["measures"]["minutes"])

        def renamed(units):
            for unit in units:
                for arm in ("reference", "candidate"):
                    unit[arm]["measures"] = {"hours": unit[arm]["measures"]["minutes"]}

        for change in (as_float, renamed, list.reverse):
            document = invented()
            original, other = document["consumers"]
            for i, unit in enumerate(original["units"]):
                unit["reference"]["measures"]["minutes"] = 20 + i
            other["units"] = copy.deepcopy(original["units"])
            change(other["units"])
            with self.subTest(change.__name__), self.assertRaisesRegex(ValueError, "same observations"):
                build_report(document)

    def test_a_gain_needs_recorded_costs_that_did_not_rise(self) -> None:
        def gain(count, cost):
            def change(units):
                for i, unit in enumerate(units):
                    unit["reference"]["met"] = i >= count
                    if cost is None:
                        unit["reference"]["measures"] = unit["candidate"]["measures"] = {}
                    else:
                        unit["candidate"]["measures"]["minutes"] = cost
            return change

        self.assertTrue(self.value_with(gain(4, 20)))
        self.assertFalse(self.value_with(gain(3, 20)))
        self.assertFalse(self.value_with(gain(4, 21)))
        self.assertFalse(self.value_with(gain(4, None)))

    def test_excluded_units_are_printed_with_their_reason(self) -> None:
        document = invented()
        document["consumers"][0]["excluded"] = [{"id": "x1", "reason": "the power failed"}]
        text = markdown(build_report(document))
        self.assertIn("Excluded units: x1: the power failed.", text)
        self.assertIn("Excluded units: none declared.", text)

    def test_the_report_says_what_it_trusts(self) -> None:
        text = markdown(build_report(invented()))
        for part in (
            "altered numbers are not detected",
            "left out without a word",
            "do not change the advice, however many",
            "not weighed against the benefit",
        ):
            self.assertIn(part, text)

    def test_malformed_campaigns_are_refused(self) -> None:
        def one(document: dict) -> dict:
            return document["consumers"][0]

        def copied(document: dict) -> None:
            document["consumers"][1]["units"] = copy.deepcopy(one(document)["units"])
            for unit in document["consumers"][1]["units"]:
                unit["id"] += "-renamed"

        cases = {
            "promotion field": lambda d: d.update(promote=True),
            "other schema": lambda d: d.update(schema_version="v2"),
            "loose margin": lambda d: d["declared"].update(margin=0.11, minimum_units=smallest_sample(0.11)),
            "zero margin": lambda d: d["declared"].update(margin=0),
            "lowered minimum": lambda d: d["declared"].update(minimum_units=5),
            "sample rule as text": lambda d: d["declared"].update(reason="trust me"),
            "bad date": lambda d: d["declared"].update(on="soon"),
            "results known as text": lambda d: d["declared"].update(results_known="no"),
            "private runs as text": lambda d: d.update(private_runs="a few"),
            "negative private runs": lambda d: d.update(private_runs=-1),
            "no consumers": lambda d: d.update(consumers=None),
            "unnamed consumer": lambda d: one(d).update(consumer=""),
            "respelled consumer": lambda d: d["consumers"][1].update(consumer="Alpha "),
            "copied observations": copied,
            "no question": lambda d: one(d).update(question=""),
            "arm as number": lambda d: one(d)["arms"].update(candidate=3),
            "no independent unit": lambda d: one(d).update(independent_units=0),
            "too many independent units": lambda d: one(d).update(independent_units=30),
            "units as object": lambda d: one(d).update(units={"u0": {}}),
            "unit as text": lambda d: one(d).update(units=["u0"]),
            "unit id as list": lambda d: one(d)["units"][0].update(id=["u0"]),
            "repeated unit": lambda d: one(d)["units"][1].update(id="u0"),
            "excluded missing": lambda d: one(d).pop("excluded"),
            "excluded as text": lambda d: one(d).update(excluded={}),
            "excluded without reason": lambda d: one(d).update(excluded=[{"id": "x", "reason": ""}]),
            "excluded and used": lambda d: one(d).update(excluded=[{"id": "u0", "reason": "it was slow"}]),
            "limits as text": lambda d: one(d).update(limits="unbroken"),
            "blank limit": lambda d: one(d).update(limits=[""]),
            "guessed burden": lambda d: one(d)["burden"].update(rework="about 2"),
            "missing burden": lambda d: one(d)["burden"].pop("rework"),
            "usage as text": lambda d: one(d)["shared_events"].update(used="yes"),
            "missing measure": lambda d: one(d)["units"][3]["candidate"].update(measures={}),
            "measures as list": lambda d: one(d)["units"][0]["reference"].update(measures=["minutes"]),
            "met as text": lambda d: one(d)["units"][0]["candidate"].update(met="yes"),
            "negative cost": lambda d: one(d)["units"][0]["candidate"].update(measures={"minutes": -1}),
            "infinite cost": lambda d: one(d)["units"][0]["candidate"].update(measures={"minutes": float("inf")}),
            "no source": lambda d: one(d).update(sources=[]),
            "short commit": lambda d: one(d)["sources"][0].update(commit="0" * 7),
            "no quote": lambda d: one(d)["sources"][0].update(quotes=[]),
            "one-letter quote": lambda d: one(d)["sources"][0].update(quotes=["a"]),
        }
        for name, change in cases.items():
            document = invented()
            change(document)
            with self.subTest(name), self.assertRaises(ValueError):
                build_report(document)

    def test_units_that_are_not_a_list_get_a_clear_refusal(self) -> None:
        document = invented()
        document["consumers"][0]["units"] = {"u0": {}}
        with self.assertRaisesRegex(ValueError, "alpha.units: expected a non-empty list of objects"):
            build_report(document)


class CommandTests(unittest.TestCase):
    def test_an_edited_report_is_refused_until_rebuilt(self) -> None:
        with tempfile.TemporaryDirectory() as temporary, contextlib.redirect_stdout(io.StringIO()):
            directory = Path(temporary) / "campaign"
            shutil.copytree(DIRECTORY, directory)
            self.assertEqual(main([str(directory)]), 0)
            for name in ("report.json", "report.md"):
                path = directory / name
                path.write_text(path.read_text(encoding="utf-8").replace("inconclusive", "adopt"), encoding="utf-8")
                with self.assertRaisesRegex(SystemExit, "stale"):
                    main([str(directory)])
                self.assertEqual(main([str(directory), "--write"]), 0)

    def test_a_quote_the_source_does_not_contain_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            checkout = Path(temporary) / "project"
            checkout.mkdir()

            def git(*args: str) -> str:
                identity = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
                return subprocess.run(
                    ["git", "-C", str(checkout), *identity, *args], check=True, capture_output=True, text=True
                ).stdout.strip()

            git("init", "-q")
            (checkout / "a.md").write_text("every invented job worked\n", encoding="utf-8")
            git("add", "a.md")
            git("commit", "-qm", "a", "--no-verify")
            source = {"repository": "https://example.invalid/project", "commit": git("rev-parse", "HEAD"), "path": "a.md"}
            document = {"consumers": [{"sources": [{**source, "quotes": ["invented job"]}]}]}
            self.assertEqual(check_sources(document, Path(temporary)), 1)
            document["consumers"][0]["sources"][0]["quotes"] = ["no job worked"]
            with self.assertRaises(ValueError):
                check_sources(document, Path(temporary))


if __name__ == "__main__":
    unittest.main()
