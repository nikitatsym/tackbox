package main_test

import (
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

func TestShellLintBatch(t *testing.T) {
	bin := buildErclint(t, "test")
	dir := t.TempDir()
	for name, text := range map[string]string{
		"ignored.sh": "a || true\n",
		"broken.sh":  "a\nif b; then\n  c\n",
		"marked.sh":  "# no-report: cleanup is best effort\na || true\n",
		"list":       "bash\tignored.sh\nbash\tmissing.sh\nposix\tbroken.sh\nposix\tmarked.sh\n",
		"approved":   "posix\tmarked.sh\n",
	} {
		if err := os.WriteFile(filepath.Join(dir, name), []byte(text), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	const swallow = "Failure becomes success; handle it or approve a no-report marker above the command"
	const unclosed = "File not checked: parser error: `if` statement must end with `fi`"
	for _, c := range []struct {
		args   []string
		code   int
		stdout string
		stderr string
	}{
		{[]string{"--paths-from", "list"}, 2,
			"ignored.sh:1: SH002: " + swallow + "\nbroken.sh:2: SH001: " + unclosed + "\n", "missing.sh"},
		{[]string{"--paths-from", "list", "--machine"}, 2,
			`{"file":"ignored.sh","line":1,"rule":"SH002","message":"` + swallow + `"}
{"checked":"ignored.sh"}
{"file":"broken.sh","line":2,"rule":"SH001","message":"` + unclosed + `"}
{"file":"marked.sh","line":2,"rule":"SH002","message":"` + swallow + `","suppressed":true,"marker_kind":"no-report","marker_line":1}
{"checked":"marked.sh"}
`, "missing.sh"},
		{[]string{"--paths-from", "approved"}, 0, "", ""},
	} {
		cmd := exec.Command(bin, append([]string{"-shell-lint"}, c.args...)...)
		cmd.Dir = dir
		var stdout, stderr strings.Builder
		cmd.Stdout, cmd.Stderr = &stdout, &stderr
		err := cmd.Run()
		var exit *exec.ExitError
		if err != nil && !errors.As(err, &exit) {
			t.Fatal(err)
		}
		if code := cmd.ProcessState.ExitCode(); code != c.code || stdout.String() != c.stdout {
			t.Errorf("%v: exit %d, want %d\n got: %s\nwant: %s", c.args, code, c.code, stdout.String(), c.stdout)
		}
		if !strings.Contains(stderr.String(), c.stderr) || (c.stderr == "") != (stderr.Len() == 0) {
			t.Errorf("%v: stderr %q, want it to name %q", c.args, stderr.String(), c.stderr)
		}
	}
}
