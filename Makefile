.DEFAULT_GOAL := run

PYTHON ?= python3
VENV_PYTHON := $(if $(wildcard .venv/Scripts/python.exe),.venv/Scripts/python.exe,.venv/bin/python)
RUN_PYTHON = $(if $(wildcard $(VENV_PYTHON)),$(VENV_PYTHON),$(PYTHON))
PROVIDER ?=
SOURCE ?= generic
STATE ?= state/company
OUT ?= output
MODEL ?=

export PYTHONPATH := $(CURDIR)/src
export PYTHONUTF8 := 1
export PYTHONDONTWRITEBYTECODE := 1
export IN OUT STATE PROVIDER SOURCE MODEL WORKERS

.PHONY: setup run test

setup:
	@gitleaks version >/dev/null 2>&1 || { echo 'Install Gitleaks 8.30.1 and add it to PATH (see README.md).' >&2; exit 1; }
	@test -f "$(VENV_PYTHON)" || "$(PYTHON)" -m venv .venv
	"$(VENV_PYTHON)" -m pip install -e '.[dev]'

run:
	@set --; \
	if [ -n "$$IN" ]; then set -- "$$@" "$$IN"; fi; \
	if [ -n "$$PROVIDER" ]; then set -- "$$@" --provider "$$PROVIDER"; fi; \
	set -- "$$@" --source "$$SOURCE" --state "$$STATE" --output "$$OUT"; \
	if [ -n "$$MODEL" ]; then set -- "$$@" --model "$$MODEL"; fi; \
	if [ -n "$$WORKERS" ]; then set -- "$$@" --workers "$$WORKERS"; fi; \
	"$(RUN_PYTHON)" -m corpdata_simple_anon run "$$@"

test:
	"$(RUN_PYTHON)" -m ruff check --no-cache src tests
	@mkdir -p tests/artifacts
	"$(RUN_PYTHON)" -m pytest -q -p no:cacheprovider --basetemp=tests/artifacts/pytest
