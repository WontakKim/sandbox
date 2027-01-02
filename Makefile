.PHONY: proto test-go

proto:
	sh scripts/proto.sh

test-go: proto
	go test -mod=readonly $(value GO_TEST_FLAGS) ./...

.PHONY: test-live
test-live: proto
	bash scripts/test-live.sh

GUEST ?= build/sbx-guest
SYSTEM_DIR ?= build/system

.PHONY: build guest system-image
build: guest
	GOOS=darwin GOARCH=arm64 CGO_ENABLED=0 go build -mod=readonly -trimpath -o build/sbx ./cmd/cli
	GOOS=darwin GOARCH=arm64 CGO_ENABLED=1 go build -mod=readonly -trimpath -o build/sbx-host ./cmd/host
	/usr/bin/codesign --force --sign - --entitlements signing/virtualization.entitlements build/sbx-host
	/usr/bin/codesign --verify --strict build/sbx-host

guest: proto
	GOOS=linux GOARCH=arm64 CGO_ENABLED=0 go build -mod=readonly -trimpath -o "$(GUEST)" ./cmd/guest

system-image:
	go run -mod=readonly ./scripts/system -guest "$(GUEST)" -out "$(SYSTEM_DIR)" -inputs "$(SYSTEM_INPUTS)"
