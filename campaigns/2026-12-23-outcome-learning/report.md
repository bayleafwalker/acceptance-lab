# Outcome campaign 2026-12-23-outcome-learning

**Moving the event contract into a shared component: inconclusive.** 0 of 2 needed consumers show decision value and measured burden.

- homelab-analytics: 1 of 29 independent units
- homelab-analytics: unknown rework, review minutes, operator minutes
- homelab-analytics: does not use the shared event contract

This report changes no policy. Adopting anything in it is an owner's decision.

Sample rule: at least 29 independent units, the fewest that can rule out a loss rate above 10% with 95% confidence when nothing is lost. The rate is a choice, not a derived value. It was set on 2026-12-23, after the results were known.

A benefit counts only if no recorded cost rises and either one cost falls by 10% or more, or 10% more units meet the requirement. With no recorded cost, or only costs that are zero everywhere, no benefit counts.

A recorded run in a private repository, which readers cannot check, was also examined. The verdict is inconclusive. It never counts towards the consumers needed.

## homelab-analytics: inconclusive

Should an approved household action be released before or after the approval is recorded?

- Method: Counterfactual Ops, used only as an experiment: three schedules on its own worker for the old order. Then hla_crash_probe.py stopped the real approve route at four points in both versions and approved again
- Reference: release, then record (before the fix). Candidate: record, then release (the fix).
- Independent units: 1 (minimum 29). The four units are crash points in one code path, so together they are one past decision.
- Requirement: The action is released exactly once. Met by the reference in 3 of 4, by the candidate in 2 of 4; 1 gained, 2 lost.
- Upper 95% bound on the rate of lost units: not computed, because these units cannot support a rate.
- Excluded units: two resolvers racing: the reason for the fix, but not run here; the project's own tests cover it.
- Burden: rework unknown, review minutes unknown, operator minutes unknown.
- Shared events: it publishes its own outcome-reference envelope and a search of its main branch found no use of Acceptance Lab.
- Decision already taken: the project adopted the candidate on 18 October, to stop two resolvers racing.

- Counterfactual Ops, old order: one effect in two of three schedules, two effects after an exit between release and record. Its worker cannot model the new order.
- Releases when stopped nowhere, before release, after release and after recording: 1, 1, 2, 1 in the old order and 1, 0, 1, 0 in the new one.
- The two losses are one window, between recording and releasing, stopped at either end. The counts also leave out the race the fix was made for, so they do not rank the two orders.
- The fix trades a repeated action for a lost one: a crash after recording and before releasing leaves the proposal approved, the action never sent and the retry refused. Commit 41f504c, the main branch on 23 December, behaves the same.
- The Home Assistant call is a stand-in. Whether such a crash has ever happened in use was not checked.
- The outcome was known before the experiment was registered, so it shows no saving over the owner's ordinary work.

## Trusted, not checked

- Each consumer entry holds its own observations. The same numbers under two names are refused, also when reordered or with renamed units or costs. Copies with altered numbers are not detected.
- Excluded units are listed with their reasons but do not change the advice, however many there are and even if the reason is that the candidate failed. A unit left out without a word is not detected.
- Burden is shown and must be known, but it is not weighed against the benefit. The owner has to judge that.
