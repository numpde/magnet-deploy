SHELL := bash
.SHELLFLAGS := -eu -o pipefail -c
.DEFAULT_GOAL := help

override DOCKER_COMPOSE := docker compose
override TEST_COMPOSE_PROJECT := magnet-deploy-test
override TEST_COMPOSE_FILE := compose/test.yml
override TEST_COMPOSE_CMD := $(DOCKER_COMPOSE) -p $(TEST_COMPOSE_PROJECT) -f $(TEST_COMPOSE_FILE)

# Docker access as root would hide ownership mistakes that the reviewed lane is
# meant to expose. Keep the host/container privilege boundary explicit.
override NON_ROOT_GUARD = if [[ ! "$$(id -u)" =~ ^[1-9][0-9]*$$ || ! "$$(id -g)" =~ ^[1-9][0-9]*$$ ]]; then printf '%s\n' 'Refusing Docker-backed checks as root.' >&2; exit 2; fi

.PHONY: help check/container-posture check test

help:
	@printf '%s\n' \
		'magnet-deploy verification' \
		'' \
		'  make check                    Run the supported repository checks.' \
		'  make check/container-posture  Build and audit the hardened CPU check lane.' \
		'  make test                     Alias for make check at the current slice.'

check/container-posture:
	@$(NON_ROOT_GUARD); \
	$(TEST_COMPOSE_CMD) config --quiet; \
	$(TEST_COMPOSE_CMD) run --build --rm --no-deps repository-posture-checker

check: check/container-posture

test: check
