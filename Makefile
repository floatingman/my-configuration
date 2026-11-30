# Makefile for https://github.com/floatingman/my-configuration
#
# Self-documented help from:
# https://marmelab.com/blog/2016/02/29/auto-documented-makefile.html

###
# Makefile configuration
###


.DEFAULT_GOAL := help

# Make output silent by default, use VERBOSE=1 make <command> ...
# to get verbose output.
ifndef VERBOSE
.SILENT:
endif

###
# Define environment variables in the beginning of the file
###

UNAME_S  := $(shell uname -s)

# Inventory behind `make configure`: inventory/localhost.yml by default
# (standalone per-machine runs; play.yml targets hosts: all, which the
# implicit localhost of `-i localhost` does not match), or inventory/hosts.yml
# through `make push`. LIMIT narrows a run to one host or group; empty means
# the whole inventory.
INVENTORY ?= inventory/localhost.yml
LIMIT ?=
LIMIT_ARG = $(if $(LIMIT),--limit $(LIMIT),)

# Use pipx-managed ansible python if available; fall back to system python3.
# pipx reports its venvs dir via `pipx environment` (grep fallback for pipx
# too old to support --value). If that fails entirely (pipx missing from the
# make shell PATH, or a PIPX_HOME mismatch), also probe both well-known venv
# locations — pipx moved from ~/.local/pipx to ~/.local/share/pipx (XDG).
# `make pip-deps` provisions pyyaml/jinja2/pytest for whichever interpreter
# wins: `pipx inject` into the venv when found, otherwise distro packages
# (pacman/apt/dnf) into /usr/bin/python3 — the pinned fallback interpreter (a
# bare `python3` would let an activated venv in the invoking shell shadow
# the interpreter the distro packages land in) — so machines running
# system-wide ansible work too instead of failing on `pipx inject`.
PIPX_VENVS      := $(shell pipx environment --value PIPX_LOCAL_VENVS 2>/dev/null || pipx environment 2>/dev/null | grep -o 'PIPX_LOCAL_VENVS=[^[:space:]]*' | cut -d= -f2)
ANSIBLE_VENV_PY := $(firstword $(wildcard $(PIPX_VENVS)/ansible/bin/python3 $(HOME)/.local/pipx/venvs/ansible/bin/python3 $(HOME)/.local/share/pipx/venvs/ansible/bin/python3))
SCRIPT_PYTHON   := $(or $(ANSIBLE_VENV_PY),/usr/bin/python3)

# Module execution interpreter: the system python every user can execute.
# On Arch that also bypasses the mode-0700 home guarding the pipx venv from
# non-root become users (aur_builder). On Fedora the system python is
# REQUIRED (libdnf5 bindings exist only there); ansible-core's py3.15
# _patches crash is handled by scripts/patch_ansible_py315.py (INSTALL.md).
# Only an extra var outranks the local-connection controller interpreter —
# env vars and ansible.cfg do not.
ANSIBLE_PYTHON_FLAGS := -e ansible_python_interpreter=/usr/bin/python3

# Used by ifdef conditionals (make lint): MUST be := (simple expansion) —
# ifdef tests the unexpanded text of recursive '=' variables, which is the
# literal '$(shell ...)' string and therefore always non-empty.
ANSIBLE_LINT_BIN := $(shell command -v ansible-lint 2>/dev/null)
YAMLLINT_BIN     := $(shell command -v yamllint 2>/dev/null)
# Currently unused: keep lazy '=' so the probes never run at parse time
# (ANSIBLE_BIN/PRE_COMMIT_BIN/PYLINT_BIN spawn full interpreter startups).
# If one gains an ifdef consumer, flip it to ':=' as above.
ANSIBLE_BIN      = $(shell ansible --version 2>&1 | head -1 | grep -q 'ansible 2' && command -v ansible)
BREW_BIN       = $(shell command -v brew 2>/dev/null)
GO_BIN         = $(shell command -v go 2>/dev/null)
LYNIS_BIN      = $(shell command -v lynis 2>/dev/null)
PRE_COMMIT_BIN = $(shell pre-commit --version 2>&1 | head -1 | grep -q 'pre-commit [12]\.' && command -v pre-commit)
PYLINT_BIN     = $(shell pylint --version 2>&1 | head -1 | grep -q 'pylint 2' && command -v pylint)
SHELLCHECK_BIN = $(shell command -v shellcheck 2>/dev/null)
SHFMT_BIN      = $(shell command -v shfmt 2>/dev/null)


.PHONY: test
test: lint syntax-check validate-profiles check-sync pytest ## Run all tests (lint + syntax check + profile validation + sync check + pytest)

.PHONY: lint
lint: ## Run yamllint and ansible-lint
ifdef YAMLLINT_BIN
	@echo 'Running yamllint...'
	yamllint .
else
	@echo 'Warning: yamllint not found, skipping'
endif
ifdef ANSIBLE_LINT_BIN
	@echo 'Running ansible-lint...'
	ansible-lint play.yml
else
	@echo 'Warning: ansible-lint not found, skipping'
endif

.PHONY: syntax-check
syntax-check: req-playbook ## Check playbook syntax
	@echo 'Checking playbook syntax...'
	ansible-playbook -i inventory/localhost.yml --syntax-check play.yml

.PHONY: bootstrap-pipx
bootstrap-pipx: ## Install pipx and add ~/.local/bin to PATH (run FIRST on a fresh system)
	@bash scripts/bootstrap-pipx.sh

.PHONY: bootstrap
bootstrap: req-pipx ## Install ansible (pipx required)
	@echo 'Bootstraping your system for ansible'
	pipx install --include-deps ansible
	@$(MAKE) --no-print-directory pip-deps

.PHONY: setup
setup: ## One-shot fresh-system setup: install pipx + PATH, then ansible
	@bash scripts/bootstrap-pipx.sh
	@export PATH="$$HOME/.local/bin:$$PATH"; \
		if command -v ansible >/dev/null 2>&1; then \
			echo 'ansible already installed'; \
		else \
			echo 'Installing ansible via pipx...'; \
			pipx install --include-deps ansible; \
		fi
	@export PATH="$$HOME/.local/bin:$$PATH"; \
		$(MAKE) --no-print-directory pip-deps
	@echo ''
	@echo 'Setup complete. Open a new shell (or: exec $$SHELL -l), then run:'
	@echo '  make install && make configure'

.PHONY: install
install: req-galaxy ## Install roles via ansible-galaxy
	@echo 'Installing roles via ansible-galaxy'
	ansible-galaxy install -r requirements.yml -f
	ansible-galaxy collection install -r requirements.yml

.PHONY: configure
.PHONY: first-boot
first-boot: req-playbook validate-deps ## Minimal first run: base + ssh + shell + dotfiles (usable machine fast)
	@echo 'Run ansible-playbook (first-boot subset)'
	ansible-playbook -i inventory/localhost.yml play.yml --ask-become-pass $(ANSIBLE_PYTHON_FLAGS) --tags base,ssh,shell,dotfiles

configure: req-playbook validate-deps ## Run ansible (optionally with TAGS="tag1,tag2"; ANSIBLE_EXTRA="-e key=val")
	@echo 'Run ansible-playbook'
ifdef TAGS
	@available_tags=$$(grep -oP 'tags: \["\K[^"]+' play.yml | sort -u); \
	invalid_tags=""; \
	for tag in $$(echo "$(TAGS)" | tr ',' ' '); do \
		if ! echo "$$available_tags" | grep -qx "$$tag"; then \
			invalid_tags="$$invalid_tags $$tag"; \
		fi; \
	done; \
	if [ -n "$$invalid_tags" ]; then \
		echo "Error: The following tag(s) do not exist:$$invalid_tags"; \
		echo ""; \
		echo "Available tags:"; \
		echo "$$available_tags" | sed 's/^/  - /'; \
		echo ""; \
		echo "Run 'make list-tags' to see all available tags."; \
		exit 1; \
	fi
	ansible-playbook -i $(INVENTORY) $(LIMIT_ARG) play.yml --ask-become-pass $(ANSIBLE_PYTHON_FLAGS) --tags "$(TAGS)" $(ANSIBLE_EXTRA)
else
	ansible-playbook -i $(INVENTORY) $(LIMIT_ARG) play.yml --ask-become-pass $(ANSIBLE_PYTHON_FLAGS) $(ANSIBLE_EXTRA)
endif


# Quick-apply shortcuts: <name>=<tags,...>. 'make apply WHAT=<name>' resolves
# the name against this table; anything else is passed through as a raw
# playbook tag (validated by the configure target, which lists valid tags on
# failure). Add a line here and it shows up in 'make apply' automatically.
APPLY_SHORTCUTS := \
	asdf=asdf \
	gpu=gpu_detect,gpu_drivers \
	homebrew=homebrew \
	nmtrust=nmtrust \
	update-tools=asdf,dotfiles,homebrew

.PHONY: rerun-failed
rerun-failed: req-playbook pip-deps ## Rerun only the roles that failed in the last playbook run
	@set -e; \
		tags="$$($(SCRIPT_PYTHON) scripts/rerun_failed.py --tags-only)"; \
		extra="$$($(SCRIPT_PYTHON) scripts/rerun_failed.py --write-extra-vars)"; \
		if [ -z "$$tags" ]; then \
			echo 'Nothing to rerun: the last run recorded no failures (or left no report).'; \
		else \
			echo "Rerunning failed roles: $$tags$$([ -n "$$extra" ] && echo " (with: $$extra)")"; \
			$(MAKE) --no-print-directory configure TAGS="$$tags" ANSIBLE_EXTRA="$$extra"; \
		fi

.PHONY: apply
ifeq ($(strip $(WHAT)),)
# Listing branch: no prerequisites. req-playbook/validate-deps would require
# ansible (and may pipx-inject deps) before a bare 'make apply' can even
# print the shortcut list; the WHAT branch below enforces them instead.
apply: ## Quick-apply a config subset: make apply WHAT=nmtrust (shortcut name or raw tags; no WHAT lists shortcuts)
	@echo 'Quick-apply shortcuts (make apply WHAT=<name>, comma-separated names or raw tags also work):'; \
	for entry in $(APPLY_SHORTCUTS); do \
		printf '  %-14s -> %s\n' "$${entry%%=*}" "$${entry#*=}"; \
	done; \
	echo ''; \
	echo 'Any playbook tag also works: make apply WHAT=rust,python'; \
	echo 'All tags: make list-tags'
else
apply: req-playbook validate-deps
	@tags=''; \
	for item in $$(echo "$(WHAT)" | tr ',' ' '); do \
		[ -n "$$item" ] || continue; \
		match=''; \
		for entry in $(APPLY_SHORTCUTS); do \
			if [ "$$item" = "$${entry%%=*}" ]; then match="$${entry#*=}"; break; fi; \
		done; \
		[ -n "$$match" ] || match="$$item"; \
		if [ -n "$$tags" ]; then tags="$$tags,$$match"; else tags="$$match"; fi; \
	done; \
	if [ -z "$$tags" ]; then \
		echo "Error: WHAT='$(WHAT)' resolves to no tags (empty or delimiters only)."; \
		echo "Run 'make apply' to list shortcuts."; \
		exit 1; \
	fi; \
	echo "Applying '$(WHAT)' -> tags: $$tags"; \
	$(MAKE) --no-print-directory configure TAGS="$$tags"
endif

.PHONY: pip-deps
pip-deps: ## Ensure pyyaml/jinja2/pytest for the scripts interpreter (pipx inject, or distro packages)
	@if $(SCRIPT_PYTHON) -c "import yaml, jinja2, pytest" >/dev/null 2>&1; then \
		exit 0; \
	elif [ -n "$(ANSIBLE_VENV_PY)" ]; then \
		echo 'Injecting python deps into the pipx ansible venv...'; \
		PATH="$$HOME/.local/bin:$$PATH" pipx inject ansible pyyaml jinja2 pytest || exit 1; \
	elif command -v pacman >/dev/null 2>&1; then \
		echo 'No pipx ansible venv; installing python deps via pacman (system python3 is the scripts interpreter)...'; \
		sudo pacman -S --needed --noconfirm python-yaml python-jinja python-pytest || exit 1; \
	elif command -v apt-get >/dev/null 2>&1; then \
		echo 'No pipx ansible venv; installing python deps via apt (system python3 is the scripts interpreter)...'; \
		sudo apt-get update -qq && sudo apt-get install -y python3-yaml python3-jinja2 python3-pytest || exit 1; \
	elif command -v dnf >/dev/null 2>&1; then \
		echo 'No pipx ansible venv; installing python deps via dnf (system python3 is the scripts interpreter)...'; \
		sudo dnf install -y python3-pyyaml python3-jinja2 python3-pytest || exit 1; \
	else \
		echo 'ERROR: cannot provision python deps: no pipx ansible venv, neither pacman, apt-get nor dnf found.' >&2; \
		echo 'Install pyyaml, jinja2 and pytest for python3, or run: make bootstrap' >&2; \
		exit 1; \
	fi
	@if ! $(SCRIPT_PYTHON) -c "import yaml, jinja2, pytest" >/dev/null 2>&1; then \
		echo 'ERROR: scripts interpreter still cannot import pyyaml/jinja2/pytest.'; \
		echo '  interpreter : $(SCRIPT_PYTHON)'; \
		echo '  pipx venvs  : $(PIPX_VENVS)'; \
		echo 'This usually means the pipx ansible venv was not found and the interpreter'; \
		echo 'fell back to system python3, but the distro packages did not land there.'; \
		echo 'Check: pipx list   (venv "ansible" must exist)   then: make bootstrap'; \
		exit 1; \
	fi

.PHONY: validate-deps
validate-deps: pip-deps ## Validate role dependency graph (no cycles, no missing roles)
	@echo 'Validating role dependency graph...'
	$(SCRIPT_PYTHON) scripts/validate_deps.py

.PHONY: check-sync
check-sync: pip-deps ## Check play.yml sync with profile definitions (CI gate)
	@echo 'Checking play.yml sync with profile definitions...'
	@$(SCRIPT_PYTHON) scripts/profile_dispatcher.py sync-playbook --check

.PHONY: pytest
pytest: pip-deps ## Run Python test suite with pytest
	@echo 'Running pytest...'
	@$(SCRIPT_PYTHON) -m pytest tests/ -v

.PHONY: sync-playbook
sync-playbook: pip-deps ## Show drift between play.yml and profile definitions
	@echo 'Checking play.yml sync with profile definitions...'
	@$(SCRIPT_PYTHON) scripts/profile_dispatcher.py sync-playbook

.PHONY: generate-playbook
generate-playbook: pip-deps ## Regenerate play.yml from profile definitions
	@echo 'Regenerating play.yml from profile definitions...'
	@$(SCRIPT_PYTHON) scripts/profile_dispatcher.py generate-playbook --write play.yml

.PHONY: list-tags
list-tags: ## List all available tags in the playbook
	@echo 'Available tags:'
	@grep -oP 'tags: \["\K[^"]+' play.yml | sort -u | sed 's/^/  - /'

.PHONY: list-profiles
list-profiles: pip-deps ## List all available configuration profiles
	@if ! $(SCRIPT_PYTHON) $(CURDIR)/scripts/profile_dispatcher.py list-profiles --format pretty; then \
		echo '  (Run make configure to set up profile dispatcher)'; \
		exit 1; \
	fi
	@echo ''
	@echo 'Usage: make profile-<name>  (e.g. make profile-i3)'
	@echo 'Add TAGS="tag1,tag2" to run specific roles within a profile'

# ---------------------------------------------------------------------------
# Dynamic profile targets
# ---------------------------------------------------------------------------

# Get list of valid profile names from available profile files (no Python dependency)
PROFILES := $(basename $(notdir $(wildcard profiles/*.yml)))

# Template for generating profile targets
# Usage: $(call profile_target,<name>)
define profile_target
.PHONY: profile-$(1)
profile-$(1): req-playbook pip-deps ## Run $(1) profile
	@echo 'Configuring $(1) profile'
	@set -e; \
		ARGS="$$($(SCRIPT_PYTHON) $(CURDIR)/scripts/profile_dispatcher.py make-args --profile $(1) 2>/dev/null)" || \
		{ echo "Error: Unknown profile '$(1)'" >&2; \
		  echo "" >&2; \
		  echo "Available profiles: $$(echo "$(PROFILES)" | sed 's/ /, /g')" >&2; \
		  exit 1; }; \
		ansible-playbook -i inventory/localhost.yml play.yml --ask-become-pass $(ANSIBLE_PYTHON_FLAGS) $$$$ARGS
endef

# Generate a target for each profile
$(foreach profile,$(PROFILES),$(eval $(call profile_target,$(profile))))

# Catch-all profile target for unknown profiles (gives a helpful error)
.PHONY: profile-%
profile-%: req-playbook pip-deps ## Run arbitrary profile (with validation)
	@echo 'Configuring $* profile'
	@ARGS="$$($(SCRIPT_PYTHON) $(CURDIR)/scripts/profile_dispatcher.py make-args --profile $* 2>/dev/null)" || \
		{ echo "Error: Unknown profile '$*'" >&2; \
		  echo "" >&2; \
		  echo "Available profiles: $$(echo "$(PROFILES)" | sed 's/ /, /g')" >&2; \
		  exit 1; }; \
	ansible-playbook -i inventory/localhost.yml play.yml --ask-become-pass $(ANSIBLE_PYTHON_FLAGS) $$ARGS

.PHONY: validate-profiles
validate-profiles: pip-deps check-sync ## Validate all profiles for correctness and check play.yml sync
	@echo 'Validating profiles...'
	@$(SCRIPT_PYTHON) $(CURDIR)/scripts/profile_dispatcher.py validate

.PHONY: all
all: install configure ## Run all goals
	@echo 'Applying R1c3'

req-pipx:
	@command -v pipx >/dev/null 2>&1 || { echo >&2 "require pipx"; exit 1; }

req-galaxy:
	@command -v ansible-galaxy >/dev/null 2>&1 || { echo >&2 "require ansible-galaxy"; exit 1; }

req-playbook:
	@command -v ansible-playbook >/dev/null 2>&1 || { echo >&2 "require ansible-playbook"; exit 1; }

req-lspci:
	@command -v lspci >/dev/null 2>&1 || { echo >&2 "require lspci (pciutils package)"; exit 1; }

req-inventory:
	@[ -f inventory/hosts.yml ] || { echo >&2 "require inventory/hosts.yml (copy inventory/hosts.example.yml)"; exit 1; }

.PHONY: push
push: req-playbook req-inventory validate-deps ## Configure the fleet (LIMIT=host|group, TAGS=..., ANSIBLE_EXTRA=...)
	@$(MAKE) --no-print-directory configure INVENTORY=inventory/hosts.yml LIMIT="$(LIMIT)" TAGS="$(TAGS)" ANSIBLE_EXTRA="$(ANSIBLE_EXTRA)" ANSIBLE_PYTHON_FLAGS=""
# No ANSIBLE_PYTHON_FLAGS above: its -e interpreter pin would override every
# host's own ansible_python_interpreter (extra vars are top precedence).
# Fleet hosts pin their interpreter in host_vars (e.g. outback's Fedora
# python3.14); inventory/hosts.yml pins /usr/bin/python3 for the rest.

.PHONY: run
run: req-playbook req-inventory ## Run a standalone playbook against the fleet: make run PLAYBOOK=bedrock-removal.yml LIMIT=host
	@[ -n "$(PLAYBOOK)" ] || { echo >&2 "PLAYBOOK required: make run PLAYBOOK=<file> [LIMIT=<host>]"; exit 1; }
	ansible-playbook -i inventory/hosts.yml $(PLAYBOOK) --ask-become-pass $(LIMIT_ARG) $(ANSIBLE_EXTRA)
# Like push: no $(ANSIBLE_PYTHON_FLAGS) so per-host interpreter pins apply.

.PHONY: inventory-graph
inventory-graph: req-inventory ## Show the fleet inventory tree
	ansible-inventory -i inventory/hosts.yml --graph

.PHONY: ping
ping: req-playbook req-inventory ## Smoke-test fleet connectivity (LIMIT=host|group)
	ansible -i inventory/hosts.yml $(or $(LIMIT),all) -m ping

.PHONY: gpu-info
gpu-info: req-lspci ## Display detected GPU information
	@echo 'Detected GPUs:'
	@lspci | grep -E "(VGA|3D|Display)" | sed 's/^[0-9a-f]*:[0-9a-f]*.[0-9a-f]* /  - /'

.PHONY: help
help:  ## print this help
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | sort -d | awk 'BEGIN {FS = ":.*?## "}; {printf "\033[36m%-30s\033[0m %s\n", $$1, $$2}'
	@echo ""
	@echo "Profile targets (generated from profiles/):"
	@for profile in $$($(SCRIPT_PYTHON) $(CURDIR)/scripts/profile_dispatcher.py list-profiles --format names 2>/dev/null); do \
		printf "\033[36m%-30s\033[0m Run $$profile profile\n" "profile-$$profile"; \
	done || true
	@echo ""
	@echo "Apply shortcuts (make apply WHAT=<name>):"
	@for entry in $(APPLY_SHORTCUTS); do \
		printf "\033[36m%-30s\033[0m -> %s\n" "$${entry%%=*}" "$${entry#*=}"; \
	done
