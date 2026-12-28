package main_test

import (
	"bufio"
	"encoding/json"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
)

// writeOpengrepStub writes a stub "opengrep" that records each scan target it
// is handed to OPENGREP_STUB_RECORD and exits 0; it never runs a real scan.
// Returns the stub's dir.
func writeOpengrepStub(t *testing.T) string {
	t.Helper()
	if runtime.GOOS == "windows" {
		return writeWindowsOpengrepStub(t, windowsRecordingStub)
	}
	dir := t.TempDir()
	script := "#!/bin/sh\n" +
		"rec=\"$OPENGREP_STUB_RECORD\"\n" +
		"skip=0\n" +
		"for a in \"$@\"; do\n" +
		"  if [ \"$skip\" = \"1\" ]; then skip=0; continue; fi\n" +
		"  case \"$a\" in\n" +
		"    scan|--error|--json|--disable-nosem) ;;\n" +
		"    --text-output=*) : > \"${a#*=}\" ;;\n" +
		"    --config) skip=1 ;;\n" +
		"    *) printf '%s\\n' \"$a\" >> \"$rec\" ;;\n" +
		"  esac\n" +
		"done\n" +
		"printf '{\"results\":[],\"errors\":[]}'\n"
	if err := os.WriteFile(filepath.Join(dir, "opengrep"), []byte(script), 0o755); err != nil {
		t.Fatal(err)
	}
	return dir
}

// manyFakePaths returns absolute path strings totaling more than minBytes. The
// opengrep wrapper never reads target files (opengrep would), so fakes suffice.
func manyFakePaths(minBytes int) []string {
	base := "/nonexistent"
	if runtime.GOOS == "windows" {
		base = filepath.Join(
			filepath.VolumeName(os.TempDir())+string(os.PathSeparator),
			"nonexistent",
		)
	}
	seg := filepath.Join(
		base,
		strings.Repeat("d", 200),
		strings.Repeat("d", 200),
		strings.Repeat("d", 200),
	)
	var paths []string
	total := 0
	for i := 0; total <= minBytes; i++ {
		p := filepath.Join(seg, fmt.Sprintf("file_%08d.go", i))
		paths = append(paths, p)
		total += len(p) + 1
	}
	return paths
}

// writeTargetList lists paths for --paths-from in a fresh repo with no .semgrepignore.
func writeTargetList(t *testing.T, paths []string) (repo, listFile string) {
	t.Helper()
	repo = makeRepo(t)
	listFile = filepath.Join(repo, "list.txt")
	if err := os.WriteFile(listFile, []byte(strings.Join(paths, "\n")+"\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	return repo, listFile
}

func TestInnerSpawnChunksHugeTargetSet(t *testing.T) {
	bin := buildOpengrepWrapper(t)
	stubDir := writeOpengrepStub(t)
	paths := manyFakePaths(1 << 20)

	total := 0
	for _, p := range paths {
		total += len(p) + 1
	}
	if total <= (1 << 20) {
		t.Fatalf("path bytes %d did not exceed 1 MiB", total)
	}

	repo, listFile := writeTargetList(t, paths)
	record := filepath.Join(t.TempDir(), "targets.txt")

	cmd := exec.Command(bin, "--opengrep", stubExe(stubDir), "--paths-from", listFile)
	cmd.Dir = repo
	cmd.Env = stubEnv(record)
	var stderr strings.Builder
	cmd.Stderr = &stderr
	if err := cmd.Run(); err != nil {
		t.Fatalf("wrapper inner spawn failed (E2BIG?): %v\nstderr: %s", err, stderr.String())
	}

	got := map[string]int{}
	f, err := os.Open(record)
	if err != nil {
		t.Fatalf("stub recorded nothing: %v", err)
	}
	defer f.Close()
	sc := bufio.NewScanner(f)
	sc.Buffer(make([]byte, 1<<20), 1<<20)
	for sc.Scan() {
		got[strings.TrimSpace(sc.Text())]++
	}
	if err := sc.Err(); err != nil {
		t.Fatalf("scan record: %v", err)
	}
	if len(got) != len(paths) {
		t.Fatalf("opengrep saw %d distinct targets across batches, want %d", len(got), len(paths))
	}
	for _, p := range paths {
		if got[p] != 1 {
			t.Fatalf("target %s reached opengrep %d times, want 1", p, got[p])
		}
	}
}

// One finding per target makes dropped batches visible.
func writeOpengrepFindingStub(t *testing.T) string {
	t.Helper()
	if runtime.GOOS == "windows" {
		return writeWindowsOpengrepStub(t, windowsFindingStub)
	}
	dir := t.TempDir()
	script := "#!/bin/sh\n" +
		"skip=0; targets=\"\"\n" +
		"for a in \"$@\"; do\n" +
		"  if [ \"$skip\" = \"1\" ]; then skip=0; continue; fi\n" +
		"  case \"$a\" in\n" +
		"    --config) skip=1 ;;\n" +
		"    scan|--error|--json|--disable-nosem) ;;\n" +
		"    --text-output=*) : > \"${a#*=}\" ;;\n" +
		"    *) targets=\"$targets $a\" ;;\n" +
		"  esac\n" +
		"done\n" +
		"printf '{\"results\":['\n" +
		"sep=\"\"\n" +
		"for t in $targets; do\n" +
		"  printf '%s{\"check_id\":\"r.go-exit-in-recover\",\"path\":\"%s\",\"start\":{\"line\":1},\"extra\":{\"message\":\"m\"}}' \"$sep\" \"$t\"\n" +
		"  sep=\",\"\n" +
		"done\n" +
		"printf '],\"errors\":[]}'\n" +
		"exit 1\n"
	if err := os.WriteFile(filepath.Join(dir, "opengrep"), []byte(script), 0o755); err != nil {
		t.Fatal(err)
	}
	return dir
}

func TestMachineFindingsMergeAcrossBatches(t *testing.T) {
	bin := buildOpengrepWrapper(t)
	stubDir := writeOpengrepFindingStub(t)
	// Enough targets to span more than one batch (above the argv byte budget), but
	// small enough to stay fast; the merge, not ARG_MAX, is under test here.
	paths := manyFakePaths(300 * 1024)

	repo, listFile := writeTargetList(t, paths)

	cmd := exec.Command(bin, "--machine", "--opengrep", stubExe(stubDir), "--paths-from", listFile)
	cmd.Dir = repo
	cmd.Env = stubEnv(filepath.Join(t.TempDir(), "unused"))
	var stdout, stderr strings.Builder
	cmd.Stdout, cmd.Stderr = &stdout, &stderr
	err := cmd.Run()

	// Findings mean exit 1; a non-ExitError would be an invocation failure.
	if ee, ok := err.(*exec.ExitError); !ok || ee.ExitCode() != 1 {
		t.Fatalf("want exit 1 (merged findings), got %v\nstderr: %s", err, stderr.String())
	}

	// Exactly one machine finding per target, deduped, across all batches - the
	// same set a single scan would emit.
	seen := map[string]int{}
	for _, line := range strings.Split(strings.TrimSpace(stdout.String()), "\n") {
		if line == "" {
			continue
		}
		var f struct {
			File string `json:"file"`
			Rule string `json:"rule"`
		}
		if err := json.Unmarshal([]byte(line), &f); err != nil {
			t.Fatalf("machine line not json: %v\n%q", err, line)
		}
		if f.Rule != "go-exit-in-recover" {
			t.Fatalf("unexpected rule %q", f.Rule)
		}
		seen[f.File]++
	}
	if len(seen) != len(paths) {
		t.Fatalf("merged %d distinct findings, want %d (batch merge lost/dup findings)", len(seen), len(paths))
	}
	for _, p := range paths {
		if seen[filepath.ToSlash(p)] != 1 {
			t.Fatalf("finding for %s appeared %d times, want 1", p, seen[filepath.ToSlash(p)])
		}
	}
}

// The scanner named by --opengrep runs; an opengrep first on PATH never does.
func TestOpengrepRunsFromItsFlagNeverFromPath(t *testing.T) {
	bin := buildOpengrepWrapper(t)
	pathStub := writeOpengrepStub(t)
	flagged := writeOpengrepFindingStub(t)
	repo := makeRepo(t)
	if err := os.WriteFile(filepath.Join(repo, "a.go"), []byte(cleanGo), 0o644); err != nil {
		t.Fatal(err)
	}
	record := filepath.Join(t.TempDir(), "targets.txt")

	cmd := exec.Command(bin, "--machine", "--opengrep", stubExe(flagged), "a.go")
	cmd.Dir = repo
	cmd.Env = append(stubEnv(record), "PATH="+pathStub+string(os.PathListSeparator)+os.Getenv("PATH"))
	var stdout, stderr strings.Builder
	cmd.Stdout, cmd.Stderr = &stdout, &stderr
	err := cmd.Run()

	if ee, ok := err.(*exec.ExitError); !ok || ee.ExitCode() != 1 {
		t.Fatalf("want exit 1 from the flagged stub's finding, got %v\nstderr: %s", err, stderr.String())
	}
	if !strings.Contains(stdout.String(), "go-exit-in-recover") {
		t.Fatalf("the flagged stub's finding is missing:\n%s", stdout.String())
	}
	if _, err := os.Stat(record); !os.IsNotExist(err) {
		t.Fatalf("the opengrep on PATH ran (record %s: %v)", record, err)
	}
}

func TestOpengrepFlagIsRequiredAndAbsolute(t *testing.T) {
	bin := buildOpengrepWrapper(t)
	repo := makeRepo(t)
	for _, tc := range []struct {
		args []string
		want string
	}{
		{[]string{"a.go"}, "--opengrep <path> is required"},
		{[]string{"--opengrep", "opengrep", "a.go"}, `--opengrep needs an absolute path, got "opengrep"`},
		{[]string{"a.go", "--opengrep"}, "--opengrep requires a path argument"},
	} {
		_, stderr, err := runWrapper(t, bin, repo, tc.args...)
		if ee, ok := err.(*exec.ExitError); !ok || ee.ExitCode() != 2 {
			t.Fatalf("%v: want exit 2, got %v\nstderr: %s", tc.args, err, stderr)
		}
		if !strings.Contains(stderr, tc.want) {
			t.Fatalf("%v: stderr lacks %q:\n%s", tc.args, tc.want, stderr)
		}
	}
}

// Windows CreateProcess cannot run shebang scripts, and raw printf cannot
// JSON-escape backslashes, so these stubs are compiled Go.
const windowsStubTargets = `package main

import (
	"os"
	"strings"
)

func scanTargets() []string {
	for i, arg := range os.Args {
		if text, ok := strings.CutPrefix(arg, "--text-output="); ok {
			if err := os.WriteFile(text, nil, 0o644); err != nil {
				panic(err)
			}
			return os.Args[i+1:]
		}
	}
	panic("no --text-output")
}
`

const windowsRecordingStub = `package main

import (
	"fmt"
	"os"
)

func main() {
	file, err := os.OpenFile(os.Getenv("OPENGREP_STUB_RECORD"), os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0o644)
	if err != nil {
		panic(err)
	}
	defer file.Close()

	for _, target := range scanTargets() {
		if _, err := fmt.Fprintln(file, target); err != nil {
			panic(err)
		}
	}
	fmt.Print(` + "`" + `{"results":[],"errors":[]}` + "`" + `)
}
`

const windowsFindingStub = `package main

import (
	"encoding/json"
	"os"
)

func main() {
	results := make([]any, 0)
	for _, target := range scanTargets() {
		results = append(results, map[string]any{
			"check_id": "r.go-exit-in-recover",
			"path":     target,
			"start":    map[string]any{"line": 1},
			"extra":    map[string]any{"message": "m"},
		})
	}
	if err := json.NewEncoder(os.Stdout).Encode(map[string]any{"results": results, "errors": []any{}}); err != nil {
		panic(err)
	}
	os.Exit(1)
}
`

func writeWindowsOpengrepStub(t *testing.T, source string) string {
	t.Helper()
	dir := t.TempDir()
	src, targets := filepath.Join(dir, "main.go"), filepath.Join(dir, "targets.go")
	for file, text := range map[string]string{src: source, targets: windowsStubTargets} {
		if err := os.WriteFile(file, []byte(text), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	bin := filepath.Join(dir, "opengrep.exe")
	cmd := exec.Command("go", "build", "-o", bin, src, targets)
	cmd.Stdout, cmd.Stderr = os.Stderr, os.Stderr
	if err := cmd.Run(); err != nil {
		t.Fatalf("build windows opengrep stub: %v", err)
	}
	return dir
}

// stubExe is the stub executable a write*Stub put in dir.
func stubExe(dir string) string {
	if runtime.GOOS == "windows" {
		return filepath.Join(dir, "opengrep.exe")
	}
	return filepath.Join(dir, "opengrep")
}

// stubEnv is the parent env with the stub's record file exported.
func stubEnv(record string) []string {
	return append(os.Environ(), "OPENGREP_STUB_RECORD="+record)
}
