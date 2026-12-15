# SchoolSync: fill in every target. On a machine with only Python 3.11+ and PostgreSQL 16,
#   make setup migrate seed run   starts the service, and   make test   runs all your tests.
# Settings come from the environment (see .env.example). Keep these targets; add more if you like.

.PHONY: setup migrate seed run test

setup:    ## create a virtual environment and install dependencies
	@echo "Creating .venv..."
	@py -3.11 -m venv .venv 2>nul || python -m venv .venv
	@.venv/Scripts/python.exe -m pip install --upgrade pip
	@.venv/Scripts/python.exe -m pip install -r requirements.txt

migrate:  ## create every table your service needs, on an empty database
	@.venv/Scripts/python.exe -m app.migrate

seed:     ## load the raw rows (hint: python seed/load_seed.py)
	@.venv/Scripts/python.exe seed/load_seed.py

run:      ## start the API on http://localhost:8000
	@.venv/Scripts/python.exe -m app

test:     ## run your unit and database tests, then tests/public against the running service
	@.venv/Scripts/python.exe -m pytest tests -v
