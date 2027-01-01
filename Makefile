.PHONY: proto test-go

proto:
	sh scripts/proto.sh

test-go: proto
	go test -mod=readonly $(value GO_TEST_FLAGS) ./...
