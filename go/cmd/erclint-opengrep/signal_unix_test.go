//go:build unix

package main

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

const killedStub = `printf '{"results":['
echo 'out of memory' >&2
kill -KILL $$
`

const findingThenKilledStub = `if [ ! -e "$0.called" ]; then
  : > "$0.called"
  for arg; do case $arg in --text-output=*) : > "${arg#*=}" ;; esac; done
  printf '{"results":[{"check_id":"r.go-exit-in-recover","path":"/first.go","start":{"line":3}}],"errors":[]}'
  exit 1
fi
` + killedStub

// A signal leaves no exit code: ExitCode() is -1, which loses to every other
// batch's code and to the initial 0.
func TestOpengrepKilledBySignalFailsTheScan(t *testing.T) {
	// Each target takes more than half the argv budget, so each gets its own batch.
	long := "/" + strings.Repeat("d", maxScanArgvBytes*2/3)
	finding := `{"file":"/first.go","line":3,"rule":"go-exit-in-recover"}` + "\n"
	for _, tc := range []struct {
		name, stub, stdout string
		args               []string
	}{
		{"only batch", killedStub, "", []string{"--machine", "/a.go"}},
		{"only batch, text output", killedStub, "", []string{"/a.go"}},
		{"batch after findings", findingThenKilledStub, finding, []string{"--machine", long + "1", long + "2"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			opengrep := filepath.Join(t.TempDir(), "opengrep")
			if err := os.WriteFile(opengrep, []byte("#!/bin/sh\n"+tc.stub), 0o755); err != nil {
				t.Fatal(err)
			}
			var stdout, stderr strings.Builder
			code, err := run(append([]string{"--opengrep", opengrep}, tc.args...), &stdout, &stderr)
			if err == nil || !strings.Contains(err.Error(), "signal: killed") {
				t.Fatalf("want the signal as an error, got code %d, err %v", code, err)
			}
			if stderr.String() != "out of memory\n" {
				t.Fatalf("opengrep's own diagnostic is lost: %q", stderr.String())
			}
			if stdout.String() != tc.stdout {
				t.Fatalf("stdout = %q, want %q", stdout.String(), tc.stdout)
			}
		})
	}
}
