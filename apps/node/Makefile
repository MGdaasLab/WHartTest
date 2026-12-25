VERSION ?= 0.1.0-dev
COMMIT := $(shell git rev-parse --short HEAD 2>/dev/null || echo unknown)
BUILD_TIME := $(shell date -u +%Y-%m-%dT%H:%M:%SZ)
PKG := github.com/MGdaasLab/WHartTest/apps/node/internal/version
LDFLAGS := -s -w -X $(PKG).Version=$(VERSION) -X $(PKG).Commit=$(COMMIT) -X $(PKG).BuildTime=$(BUILD_TIME)

.PHONY: vet test build build-all clean

vet:
	go vet ./...

test:
	go test -race -v ./...

build:
	CGO_ENABLED=0 go build -trimpath -ldflags "$(LDFLAGS)" -o dist/wharttest-node ./cmd/wharttest-node

build-all:
	@mkdir -p dist
	CGO_ENABLED=0 GOOS=windows GOARCH=amd64 go build -trimpath -ldflags "$(LDFLAGS)" -o dist/wharttest-node-windows-amd64.exe ./cmd/wharttest-node
	CGO_ENABLED=0 GOOS=windows GOARCH=arm64 go build -trimpath -ldflags "$(LDFLAGS)" -o dist/wharttest-node-windows-arm64.exe ./cmd/wharttest-node
	CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build -trimpath -ldflags "$(LDFLAGS)" -o dist/wharttest-node-linux-amd64 ./cmd/wharttest-node
	CGO_ENABLED=0 GOOS=linux GOARCH=arm64 go build -trimpath -ldflags "$(LDFLAGS)" -o dist/wharttest-node-linux-arm64 ./cmd/wharttest-node
	CGO_ENABLED=0 GOOS=linux GOARCH=loong64 go build -trimpath -ldflags "$(LDFLAGS)" -o dist/wharttest-node-linux-loong64 ./cmd/wharttest-node
	CGO_ENABLED=0 GOOS=darwin GOARCH=amd64 go build -trimpath -ldflags "$(LDFLAGS)" -o dist/wharttest-node-darwin-amd64 ./cmd/wharttest-node
	CGO_ENABLED=0 GOOS=darwin GOARCH=arm64 go build -trimpath -ldflags "$(LDFLAGS)" -o dist/wharttest-node-darwin-arm64 ./cmd/wharttest-node

clean:
	rm -rf dist
