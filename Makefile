.PHONY: proto test-go

proto:
	sh scripts/proto.sh

test-go: proto
	go test -mod=readonly $(value GO_TEST_FLAGS) ./...

GUEST ?= build/sbx-guest
SYSTEM_DIR ?= build/system

.PHONY: system-image
system-image:
	go run -mod=readonly ./scripts/system -guest "$(GUEST)" -out "$(SYSTEM_DIR)" -inputs "$(SYSTEM_INPUTS)"
