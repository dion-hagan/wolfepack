VERSION ?= $(shell cat ../../VERSION 2>/dev/null || echo 1.0.0)
COMMIT  ?= $(shell git rev-parse --short HEAD 2>/dev/null || echo dev)
DATE    ?= $(shell date -u +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || echo unknown)
PKG      = github.com/dion-hagan/wolfepack/packages/howl/internal/version
LDFLAGS  = -s -w -X '$(PKG).Version=$(VERSION)' -X '$(PKG).Commit=$(COMMIT)' -X '$(PKG).BuildDate=$(DATE)'

.PHONY: build test vet tidy cross

tidy:
	go mod tidy

vet:
	go vet ./...

test:
	go test -v ./...

build:
	CGO_ENABLED=0 go build -ldflags "$(LDFLAGS)" -o bin/howl ./cmd/howl

cross:
	mkdir -p ../../dist/howl
	CGO_ENABLED=0 GOOS=windows GOARCH=amd64 go build -ldflags "$(LDFLAGS)" -o ../../dist/howl/howl-windows-amd64.exe ./cmd/howl
	CGO_ENABLED=0 GOOS=windows GOARCH=arm64 go build -ldflags "$(LDFLAGS)" -o ../../dist/howl/howl-windows-arm64.exe ./cmd/howl
	CGO_ENABLED=0 GOOS=darwin  GOARCH=arm64 go build -ldflags "$(LDFLAGS)" -o ../../dist/howl/howl-darwin-arm64 ./cmd/howl
	CGO_ENABLED=0 GOOS=darwin  GOARCH=amd64 go build -ldflags "$(LDFLAGS)" -o ../../dist/howl/howl-darwin-amd64 ./cmd/howl
	CGO_ENABLED=0 GOOS=linux   GOARCH=amd64 go build -ldflags "$(LDFLAGS)" -o ../../dist/howl/howl-linux-amd64 ./cmd/howl
	CGO_ENABLED=0 GOOS=linux   GOARCH=arm64 go build -ldflags "$(LDFLAGS)" -o ../../dist/howl/howl-linux-arm64 ./cmd/howl
