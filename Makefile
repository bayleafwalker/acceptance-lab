PYTHON ?= python3
export PYTHONPATH := src

.PHONY: validate test schema demo campaign cohort compile clean

validate: compile test schema demo campaign cohort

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
COHORT_PIN ?= bd465001f9b5faa3d23d2c6f0076b6d72c79386471fc201d669d5acfc1be9204

cohort:
	$(PYTHON) -m acceptance_lab score-cohort --cohort cohorts/delegated-work \
		--submission cohorts/delegated-work/recorded.json --pin $(COHORT_PIN) \
		--check-recorded --out .demo/reports/cohort.json

clean:
	rm -rf .demo .acceptance-lab build dist *.egg-info src/*.egg-info
	find . -type d -name __pycache__ -prune -exec rm -rf {} +
