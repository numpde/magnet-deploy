# Shared package, build, test, deployment and retirement mechanisms.
.DEFAULT_GOAL := help
override REPOSITORY_ROOT := $(abspath $(dir $(lastword $(MAKEFILE_LIST))))
include make/bootstrap/acquisition/tools/provider.mk

override export MAGNET_DIR_INPUT := $(value MAGNET_DIR)
unexport MAGNET_DIR

help:
	@printf '%s\n' \
	  'Packages: make packages/tool|prepare|lock|stage|apply|acquire|check PROFILE=<declared target> WHEELHOUSE=<pool> DOCKER_CONTEXT=<context>' \
	  'Build: make build PROFILE=<declared target> WHEELHOUSE=<pool> DOCKER_CONTEXT=<context>' \
	  'Test: make test PROFILE=<declared target> TEST_SUITE=unit|contract|integration|repository DOCKER_CONTEXT=<context>' \
	  'Deploy: make config|up|down|status|logs DEPLOYMENT=<name> DOCKER_CONTEXT=<context>' \
	  'Retire: make images/retire DOCKER_CONTEXT=<context>'

provider-tools/verify-checked-in-source-hashes:
	@python3 -I -S -B make/bootstrap/acquisition/acquisition_tool/source_update.py verify --source-dir make/bootstrap/acquisition

provider-tools/update-checked-in-source-from-pinned-release:
	@bash make/bootstrap/acquisition/acquisition_tool/maintain_source.sh update --source-dir make/bootstrap/acquisition --pin-file make/bootstrap/release.json

provider-tools/import-checked-in-source: private export SOURCE_ARCHIVE_INPUT := $(value INPUT_RELEASE_ARCHIVE)
provider-tools/import-checked-in-source:
	@python3 -I -S -B make/bootstrap/acquisition/acquisition_tool/source_update.py import --source-dir make/bootstrap/acquisition --pin-file make/bootstrap/release.json --archive "$$SOURCE_ARCHIVE_INPUT"

# This external-sibling projection is intentionally outside `make test`: a
# deploy checkout does not imply that the research checkout is present.
e01-closure/check e01-closure/write:
	@MAGNET_DIR="$${MAGNET_DIR_INPUT}" models/e_01_jvae_nmrexp/render_magnet_closure.sh "--$(@F)"

e01-release/check:
	@models/e_01_jvae_nmrexp/render_release.sh --check

e01-release/write:
	@models/e_01_jvae_nmrexp/render_release.sh --write

e02-closure/check e02-closure/write:
	@MAGNET_DIR="$${MAGNET_DIR_INPUT}" models/e_02_ch_nmrexp/render_magnet_closure.sh "--$(@F)"

e02-release/check:
	@models/e_02_ch_nmrexp/render_release.sh --check

e02-release/write:
	@models/e_02_ch_nmrexp/render_release.sh --write

g01-closure/check g01-closure/write:
	@MAGNET_DIR="$${MAGNET_DIR_INPUT}" models/g_01_nmr_forward/render_magnet_closure.sh "--$(@F)"

g01-release/check:
	@models/g_01_nmr_forward/render_release.sh --check

g01-release/write:
	@models/g_01_nmr_forward/render_release.sh --write


provider/test/g01/api test/generation-oom:
	@$(provider_inputs); exec bash "$(REPOSITORY_ROOT)/scripts/$$(test '$@' = provider/test/g01/api && printf g01-public-api || printf test-generation-oom).sh"
override export API_ORIGIN_INPUT := $(value API_ORIGIN)
override export API_ORIGIN_INPUT_ORIGIN := $(origin API_ORIGIN)
unexport API_ORIGIN
override export PROJECT_REF_INPUT := $(value PROJECT_REF)
override export PROJECT_REF_INPUT_ORIGIN := $(origin PROJECT_REF)
unexport PROJECT_REF
override export PROVIDER_REF_INPUT := $(value PROVIDER_REF)
override export PROVIDER_REF_INPUT_ORIGIN := $(origin PROVIDER_REF)
unexport PROVIDER_REF
override export CLIENT_CREDENTIAL_INPUT := $(value CLIENT_CREDENTIAL)
override export CLIENT_CREDENTIAL_INPUT_ORIGIN := $(origin CLIENT_CREDENTIAL)
unexport CLIENT_CREDENTIAL
override export OUTPUT_INPUT := $(value OUTPUT)
override export OUTPUT_INPUT_ORIGIN := $(origin OUTPUT)
unexport OUTPUT
override export API_CLIENT_IMAGE_INPUT := $(value API_CLIENT_IMAGE)
override export API_CLIENT_IMAGE_INPUT_ORIGIN := $(origin API_CLIENT_IMAGE)
unexport API_CLIENT_IMAGE
override export G01_RUNNER_IMAGE_INPUT := $(value G01_RUNNER_IMAGE)
override export G01_RUNNER_IMAGE_INPUT_ORIGIN := $(origin G01_RUNNER_IMAGE)
unexport G01_RUNNER_IMAGE
override export E01_CHECKPOINT_INPUT := $(value E01_CHECKPOINT)
override export E01_CHECKPOINT_INPUT_ORIGIN := $(origin E01_CHECKPOINT)
unexport E01_CHECKPOINT
override export E01_CONFIG_INPUT := $(value E01_CONFIG)
override export E01_CONFIG_INPUT_ORIGIN := $(origin E01_CONFIG)
unexport E01_CONFIG
override export E02_CHECKPOINT_INPUT := $(value E02_CHECKPOINT)
override export E02_CHECKPOINT_INPUT_ORIGIN := $(origin E02_CHECKPOINT)
unexport E02_CHECKPOINT
override export E02_CONFIG_INPUT := $(value E02_CONFIG)
override export E02_CONFIG_INPUT_ORIGIN := $(origin E02_CONFIG)
unexport E02_CONFIG
override export G01_CHECKPOINT_INPUT := $(value G01_CHECKPOINT)
override export G01_CHECKPOINT_INPUT_ORIGIN := $(origin G01_CHECKPOINT)
unexport G01_CHECKPOINT
override export G01_CONFIG_INPUT := $(value G01_CONFIG)
override export G01_CONFIG_INPUT_ORIGIN := $(origin G01_CONFIG)
unexport G01_CONFIG

upstream-contracts/check upstream-contracts/write upstream-contracts/diff:
	@$(provider_inputs); exec bash "$(REPOSITORY_ROOT)/scripts/upstream-contracts.sh" '$(@F)'
override export NMR_API_V1_DIR_INPUT := $(value NMR_API_V1_DIR)
override export NMR_API_V1_DIR_INPUT_ORIGIN := $(origin NMR_API_V1_DIR)
unexport NMR_API_V1_DIR
override export NMR_API_V1_CANDIDATE_REVISION_INPUT := $(value NMR_API_V1_CANDIDATE_REVISION)
override export NMR_API_V1_CANDIDATE_REVISION_INPUT_ORIGIN := $(origin NMR_API_V1_CANDIDATE_REVISION)
unexport NMR_API_V1_CANDIDATE_REVISION

check/g01-release-inputs:
	@source "$(provider_tools)/container_operation.sh"; \
	operation_begin --host "$(REPOSITORY_ROOT)" test g01-release-inputs; \
	operation_call --controller 'verify literal G01 release inputs' untimed stdio bash "$(REPOSITORY_ROOT)/repository_checks/check-g01-release-inputs.sh"
