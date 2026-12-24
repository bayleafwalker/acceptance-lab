PYTHON ?= python3
export PYTHONPATH := src

.PHONY: validate test schema demo campaign cohort outcomes compile clean

validate: compile test schema demo campaign cohort outcomes

test:
	$(PYTHON) -m unittest discover -s tests -v

schema:
	$(PYTHON) scripts/validate_schemas.py

compile:
	$(PYTHON) -m compileall -q src tests scripts

demo:
	$(PYTHON) -m acceptance_lab demo --workspace .demo

campaign:
	$(PYTHON) scripts/run_campaign.py

# Override from outside the checkout to test against a digest this repository does not hold.
COHORT_PIN ?= 6c80da0bba5c344f89dba023ebc784e7e432b42ee7ce50627c7add75c5c62d3b

cohort:
	$(PYTHON) -m acceptance_lab score-cohort --cohort cohorts/delegated-work \
		--submission cohorts/delegated-work/recorded.json --pin $(COHORT_PIN) \
		--check-recorded --out .demo/reports/cohort.json

outcomes:
	$(PYTHON) -m acceptance_lab.outcomes campaigns/2026-12-23-outcome-learning

clean:
	rm -rf .demo .acceptance-lab build dist *.egg-info src/*.egg-info
	find . -type d -name __pycache__ -prune -exec rm -rf {} +
