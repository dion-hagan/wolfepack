package updater

import "testing"

func TestSemVerOrderingAndChannel(t *testing.T) {
	b1, ok := ParseSemVer("v1.2.0-beta.1")
	if !ok {
		t.Fatal("failed to parse beta semver")
	}
	rel, ok := ParseSemVer("1.2.0")
	if !ok {
		t.Fatal("failed to parse release semver")
	}
	if Compare(rel, b1) <= 0 {
		t.Fatalf("expected 1.2.0 > 1.2.0-beta.1")
	}
	if _, ok := ParseSemVer("not-a-version"); ok {
		t.Fatalf("expected invalid version to fail parse")
	}
}
