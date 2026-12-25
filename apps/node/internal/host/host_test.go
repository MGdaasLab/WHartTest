package host

import "testing"

func TestParseOSReleasePrettyName(t *testing.T) {
	sample := `# comment
NAME="Kylin Linux Advanced Server"
VERSION="V10 (Sword)"
PRETTY_NAME="Kylin Linux Advanced Server V10 (Sword)"
`
	if got := parseOSReleasePrettyName(sample); got != "Kylin Linux Advanced Server V10 (Sword)" {
		t.Fatalf("got %q", got)
	}

	if got := parseOSReleasePrettyName(`NAME="UOS 20"`); got != "UOS 20" {
		t.Fatalf("fallback NAME failed: %q", got)
	}
}

func TestDetectProfileBasics(t *testing.T) {
	p := Detect()
	if p.Hostname == "" || p.OSName == "" || p.Arch == "" || len(p.Shells) == 0 {
		t.Fatalf("incomplete profile: %+v", p)
	}
}
