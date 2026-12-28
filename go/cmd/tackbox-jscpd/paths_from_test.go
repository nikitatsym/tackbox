package main

import (
	"os"
	"path/filepath"
	"slices"
	"testing"
)

// --paths-from feeds the file set through a list-file instead of positional
// argv, so parseArgs must read it into files (order preserved) and never leave
// the flag or its path among the files.
func TestParseArgsReadsPathsFrom(t *testing.T) {
	dir := t.TempDir()
	list := filepath.Join(dir, "list.txt")
	if err := os.WriteFile(list, []byte("x.go\nz.java\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	opts, err := parseArgs([]string{
		"--report", "/tmp/report.json",
		"--callable-zones", "/tmp/zones.json",
		"--paths-from", list,
	})
	if err != nil {
		t.Fatalf("parseArgs: %v", err)
	}
	if opts.report != "/tmp/report.json" || opts.zones != "/tmp/zones.json" {
		t.Fatalf("report/zones = %q/%q", opts.report, opts.zones)
	}
	want := []string{"x.go", "z.java"}
	if !slices.Equal(opts.files, want) {
		t.Fatalf("files = %v, want %v", opts.files, want)
	}
}
