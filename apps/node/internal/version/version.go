// Package version holds build-time version metadata for wharttest-node.
package version

// Version, Commit, and BuildTime may be overridden via -ldflags at build time.
var (
	Version   = "0.1.0-dev"
	Commit    = "unknown"
	BuildTime = "unknown"
)
