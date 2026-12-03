.DEFAULT_GOAL := help

PYTHON ?= python3
PIPX ?= pipx
VENV ?= .venv
BIN := $(VENV)/bin
PY := $(BIN)/python
PIP := $(PY) -m pip
COMPILE := $(BIN)/pip-compile --strip-extras

# Optional dependency extra to also install (a name from pyproject.toml): its
# committed lock requirements-<EXTRA>.txt is installed by `make dev` and
# injected by `make install`. Usage: make install EXTRA=gui / make dev EXTRA=gui.
EXTRA ?=

# Termux (Android) is where $PREFIX points into /data/data/com.termux
# ($TERMUX_VERSION as a fallback signal). There, dependency installs take the
# Termux User Repository PyPI index for prebuilt Android wheels -- PyPI has
# none for compiled packages such as pydantic-core (Rust), which would
# otherwise mean a source build on device -- and wheels only, so a package
# the index has not built yet fails fast instead of starting that build.
TERMUX := $(or $(findstring com.termux,$(PREFIX)),$(TERMUX_VERSION))
ifneq ($(TERMUX),)
PIPFLAGS := --extra-index-url https://termux-user-repository.github.io/pypi/ --only-binary :all:
INJECTARGS := --pip-args='$(PIPFLAGS)'
endif

.PHONY: help
help: ## Show available make targets.
	@awk 'BEGIN {FS = ":.*##"} /^[a-zA-Z0-9_-]+:.*?##/ { printf "  %-15s %s\n", $$1, $$2 }' $(MAKEFILE_LIST)

.PHONY: venv
venv: ## Create a local virtual environment.
	@test -d $(VENV) || $(PYTHON) -m venv $(VENV)

.PHONY: lock
lock: venv ## Re-resolve dependencies; rewrite requirements*.txt (keeps current versions).
	$(PIP) install -q pip-tools
	$(COMPILE) -o requirements.txt pyproject.toml
	$(COMPILE) --extra dev -c requirements.txt -o requirements-dev.txt pyproject.toml
	$(COMPILE) --extra gui -c requirements.txt -o requirements-gui.txt pyproject.toml

.PHONY: upgrade
upgrade: venv ## Re-resolve all dependencies to their latest versions.
	$(PIP) install -q pip-tools
	$(COMPILE) --upgrade -o requirements.txt pyproject.toml
	$(COMPILE) --upgrade --extra dev -c requirements.txt -o requirements-dev.txt pyproject.toml
	$(COMPILE) --upgrade --extra gui -c requirements.txt -o requirements-gui.txt pyproject.toml

.PHONY: dev
dev: venv ## Install locked dev dependencies and pkit (editable) into the venv. [EXTRA=gui]
	@test -f requirements-dev.txt || $(MAKE) lock
	$(PIP) install $(PIPFLAGS) -r requirements-dev.txt $(if $(EXTRA),-r requirements-$(EXTRA).txt)
	$(PIP) install --no-deps -e .

.PHONY: install
install: ## Install pkit globally with pipx using locked runtime deps. [EXTRA=gui]
	@test -f requirements.txt || $(MAKE) lock
	$(PIPX) install --force --pip-args='--constraint requirements.txt' .
	$(if $(EXTRA),$(PIPX) inject pkit --force -r requirements-$(EXTRA).txt $(INJECTARGS))

.PHONY: uninstall
uninstall: ## Remove the global pkit installation managed by pipx.
	$(PIPX) uninstall pkit

.PHONY: test
test: ## Run tests (pytest-xdist, all cores; PYARGS="-n0" for serial).
	$(PY) -m pytest -n auto $(PYARGS)

.PHONY: coverage
coverage: ## Run tests with coverage (parallel via pytest-xdist).
	$(PY) -m pytest -n auto --cov=pkit --cov-report=term-missing

.PHONY: lint
lint: ## Run ruff lint checks.
	$(BIN)/ruff check .

.PHONY: lint-fix
lint-fix: ## Run safe ruff lint fixes.
	$(BIN)/ruff check --fix .

.PHONY: format
format: ## Format code with ruff.
	$(BIN)/ruff format .

.PHONY: format-check
format-check: ## Check formatting without changing files.
	$(BIN)/ruff format --check .

.PHONY: typecheck
typecheck: ## Run ty type checks.
	$(BIN)/ty check

.PHONY: check
check: format-check lint typecheck coverage ## Run full local check.

.PHONY: fix
fix: lint-fix format ## Apply safe lint fixes and formatting.

.PHONY: bump
bump: ## Set the project version. Usage: make bump VERSION=x.y.z
	$(if $(VERSION),,$(error usage: make bump VERSION=x.y.z))
	@echo "$(VERSION)" | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+([.-]?[0-9A-Za-z][0-9A-Za-z.-]*)?$$' || { echo "error: VERSION must look like x.y.z"; exit 2; }
	@sed -n 's/^version = "\(.*\)"/\1/p' pyproject.toml | grep -q . || { echo "error: no version field found in pyproject.toml"; exit 1; }
	sed -i 's/^version = ".*"/version = "$(VERSION)"/' pyproject.toml
	@echo "pyproject.toml version set to $(VERSION)"

.PHONY: release
release: ## Bump VERSION, run full check, commit, and tag. Usage: make release VERSION=x.y.z
	$(if $(VERSION),,$(error usage: make release VERSION=x.y.z))
	@command -v git >/dev/null 2>&1 || { echo "error: git is required for release."; exit 1; }
	@test "$$(git rev-parse --abbrev-ref HEAD)" = "main" || { echo "error: release from the main branch."; exit 1; }
	@git diff --quiet && git diff --cached --quiet || { echo "error: working tree is not clean; commit or stash changes first."; exit 1; }
	$(MAKE) dev
	$(MAKE) bump VERSION=$(VERSION)
	$(MAKE) check
	git add pyproject.toml
	git commit -m "Release v$(VERSION)"
	git tag -a "v$(VERSION)" -m "v$(VERSION)"
	@echo "Tagged v$(VERSION). Push with: git push origin main v$(VERSION)"

.PHONY: setup-remotes
setup-remotes: ## Configure origin for GitHub (fetch) and Codefloe (push).
	@git config --remove-section remote.origin
	@git remote add origin git@github.com:esperoj/pkit.git
	@git remote set-url --push origin git@github.com:esperoj/pkit.git
	@git remote set-url --add --push origin git@codefloe.com:esperoj/pkit.git
	@echo "Remotes configured:"
	@git remote -v

.PHONY: setup
setup: setup-remotes install ## Configure remotes and install the global CLI.

.PHONY: clean
clean: ## Remove caches and build artifacts.
	rm -rf .pytest_cache .ruff_cache .coverage coverage.xml htmlcov build dist *.egg-info
	find . -type d -name __pycache__ -prune -exec rm -rf {} +
	find . -type f -name "*.pyc" -delete

.PHONY: distclean
distclean: clean ## Remove caches, build artifacts, and the virtual environment.
	rm -rf $(VENV)
