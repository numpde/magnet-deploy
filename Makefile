SHELL := bash
.SHELLFLAGS := -eu -o pipefail -c
.DEFAULT_GOAL := help

override DOCKER_COMPOSE := docker compose
override TEST_COMPOSE_PROJECT := magnet-deploy-test
override TEST_COMPOSE_FILE := compose/test.yml
override TEST_COMPOSE_CMD := $(DOCKER_COMPOSE) -p $(TEST_COMPOSE_PROJECT) -f $(TEST_COMPOSE_FILE)
override LOCK_COMPOSE_PROJECT := magnet-deploy-lock
override LOCK_COMPOSE_FILE := compose/lock.yml
override LOCK_COMPOSE_CMD := LOCK_UID="$$(id -u)" LOCK_GID="$$(id -g)" $(DOCKER_COMPOSE) -p $(LOCK_COMPOSE_PROJECT) -f $(LOCK_COMPOSE_FILE)

# Docker access as root would hide ownership mistakes that the reviewed lane is
# meant to expose. Keep the host/container privilege boundary explicit.
override NON_ROOT_GUARD = if [[ ! "$$(id -u)" =~ ^[1-9][0-9]*$$ || ! "$$(id -g)" =~ ^[1-9][0-9]*$$ ]]; then printf '%s\n' 'Refusing Docker-backed checks as root.' >&2; exit 2; fi

.PHONY: help lock/write lock/check check/container-posture test/unit test/contract check test

help:
	@printf '%s\n' \
		'magnet-deploy verification' \
		'' \
		'  make lock/write               Resolve and rewrite the exact dependency lock (networked).' \
		'  make lock/check               Resolve and byte-check the dependency lock (networked).' \
		'  make check                    Run the supported repository checks.' \
		'  make check/container-posture  Build and audit the hardened CPU check lane.' \
		'  make test/unit                Run installed-package unit tests without network.' \
		'  make test/contract            Run installed-package contract tests without network.' \
		'  make test                     Alias for make check at the current slice.'

# Both lock lanes render through the same pinned service and temporary output.
# The checkout is updated only after successful resolution; check never writes it.
lock/write:
	@$(NON_ROOT_GUARD); \
	tmp="$$(mktemp -d)"; checkout_tmp=".requirements.lock.tmp.$$$$"; \
	trap 'rm -rf "$$tmp" "$$checkout_tmp"' EXIT; \
	cp requirements.lock "$$tmp/requirements.lock"; \
	$(LOCK_COMPOSE_CMD) run --build --rm --no-deps --volume "$$tmp:/out" dependency-lock-renderer; \
	install -m 0644 "$$tmp/requirements.lock" "$$checkout_tmp"; \
	mv -f "$$checkout_tmp" requirements.lock

lock/check:
	@$(NON_ROOT_GUARD); \
	tmp="$$(mktemp -d)"; trap 'rm -rf "$$tmp"' EXIT; \
	cp requirements.lock "$$tmp/requirements.lock"; \
	$(LOCK_COMPOSE_CMD) run --build --rm --no-deps --volume "$$tmp:/out" dependency-lock-renderer; \
	cmp requirements.lock "$$tmp/requirements.lock"

check/container-posture:
	@$(NON_ROOT_GUARD); \
	$(TEST_COMPOSE_CMD) config --quiet; \
	$(TEST_COMPOSE_CMD) run --build --rm --no-deps --entrypoint python \
		python-unit-test-runner -P /test-suites/repository/run_unittest.py \
		/test-suites/repository

test/unit:
	@$(NON_ROOT_GUARD); \
	$(TEST_COMPOSE_CMD) run --build --rm --no-deps --entrypoint python \
		python-unit-test-runner -P /test-suites/repository/run_unittest.py \
		/test-suites/unit

test/contract:
	@$(NON_ROOT_GUARD); \
	$(TEST_COMPOSE_CMD) run --build --rm --no-deps --entrypoint python \
		python-unit-test-runner -P /test-suites/repository/run_unittest.py \
		/test-suites/contract

check: check/container-posture test/unit test/contract

test: check
