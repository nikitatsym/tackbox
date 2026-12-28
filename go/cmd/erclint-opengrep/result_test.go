package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/nikitatsym/tackbox/go/internal/wrapcli"
)

const answersEnv = "OPENGREP_TEST_ANSWERS"

type answer struct {
	Result string
	Exit   int
}

// The test binary stands in for Opengrep, keyed by the last target.
func TestMain(m *testing.M) {
	if raw := os.Getenv(answersEnv); raw != "" {
		var answers map[string]answer
		if err := json.Unmarshal([]byte(raw), &answers); err != nil {
			panic(err)
		}
		target := filepath.Base(os.Args[len(os.Args)-1])
		for _, arg := range os.Args {
			if file, ok := strings.CutPrefix(arg, "--text-output="); ok {
				if err := os.WriteFile(file, []byte(target+"\n"), 0o644); err != nil {
					panic(err)
				}
			}
		}
		fmt.Print(answers[target].Result)
		os.Exit(answers[target].Exit)
	}
	os.Exit(m.Run())
}

func scan(t *testing.T, answers map[string]answer, args ...string) (code int, stdout, stderr string, err error) {
	t.Helper()
	raw, err := json.Marshal(answers)
	if err != nil {
		t.Fatal(err)
	}
	t.Setenv(answersEnv, string(raw))
	self, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	var out, errOut strings.Builder
	code, err = run(append([]string{"--opengrep", self}, args...), &out, &errOut)
	return code, out.String(), errOut.String(), err
}

func errorResult(kind, level string, code int, ruleID, message string) string {
	raw, err := json.Marshal(map[string]any{
		"results": []any{},
		"errors": []any{map[string]any{
			"type": kind, "level": level, "code": code, "rule_id": ruleID, "message": message,
		}},
	})
	if err != nil {
		panic(err)
	}
	return string(raw)
}

func TestScanResultDecidesTheVerdict(t *testing.T) {
	target := filepath.Join(t.TempDir(), "a.go")
	textFile := filepath.Join(t.TempDir(), "console.txt")
	const found = `{"file":"/a.go","line":3,"rule":"x"}` + "\n"
	for name, tc := range map[string]struct {
		answer answer
		code   int
		stdout string // in machine mode
		stderr string // substring, or empty for silence
		failed bool
		defect string // stage, or empty for a local failure
	}{
		"clean": {answer: answer{`{"results":[],"errors":[]}`, 0}},
		"rule timed out, opengrep exits 0": {
			answer: answer{errorResult("Timeout", "warn", 2, "r.x", "Timeout when running x on a.go:\n "), 0},
			code:   2, stderr: "scan incomplete: Timeout when running x on a.go:\n",
		},
		"target parsed in part, nothing found": {
			answer: answer{errorResult("PartialParsing", "warn", 3, "", "Syntax error at line a.go:14:\n `x` was unexpected"), 0},
			code:   2, stderr: "scan incomplete: Syntax error at line a.go:14: `x` was unexpected\n",
		},
		"target parsed in part, finding in the parsed part": {
			answer: answer{`{"results":[{"check_id":"r.x","path":"/a.go","start":{"line":3}}],` +
				`"errors":[{"code":3,"level":"warn","rule_id":null,"message":"Syntax error at line a.go:14"}]}`, 1},
			code: 2, stdout: found, stderr: "scan incomplete: Syntax error at line a.go:14\n",
		},
		"parse error quotes the rest of the target": {
			answer: answer{errorResult("PartialParsing", "warn", 3, "", "Syntax error at line a.go:14: "+strings.Repeat("x", 9000)), 0},
			code:   2, stderr: "at line a.go:14: " + strings.Repeat("x", 200),
		},
		"target is gone": {
			answer: answer{errorResult("SemgrepError", "error", 2, "", "File not found: a.go"), 2},
			code:   2, stderr: "File not found: a.go",
		},
		"rule rejected": {
			answer: answer{errorResult("Rule parse error", "error", 2, "r.x", "Invalid pattern for Go"), 2},
			code:   2, stderr: "Invalid pattern for Go", failed: true, defect: "opengrep-rules",
		},
		"rule file rejected": {
			answer: answer{errorResult("Invalid YAML", "error", 5, "", "Invalid YAML at line 1"), 7},
			code:   7, stderr: "Invalid YAML at line 1", failed: true, defect: "opengrep-rules",
		},
		"no answer after a crash": {answer: answer{"", 2}, code: 2, failed: true},
		"empty answer":            {answer: answer{"", 0}, failed: true, defect: "opengrep-output"},
		"null":                    {answer: answer{"null", 0}, failed: true, defect: "opengrep-output"},
		"no fields":               {answer: answer{"{}", 0}, failed: true, defect: "opengrep-output"},
		"cut off":                 {answer: answer{`{"results":[`, 1}, code: 1, failed: true, defect: "opengrep-output"},
		"one finding lacks a rule, another a location": {
			answer: answer{`{"results":[{"path":"/a.go","start":{"line":1}},{"check_id":"r.y"},` +
				`{"check_id":"r.x","path":"/a.go","start":{"line":3}}],"errors":[]}`, 1},
			code: 1, stdout: `{"rule":"y"}` + "\n" + found, failed: true, defect: "opengrep-output",
		},
	} {
		for mode, args := range map[string][]string{"both": {"--machine", "--text", textFile, target}, "text": {target}} {
			t.Run(name+"/"+mode, func(t *testing.T) {
				code, stdout, stderr, err := scan(t, map[string]answer{"a.go": tc.answer}, args...)
				if code != tc.code || (err != nil) != tc.failed {
					t.Fatalf("got exit %d, err %v; want exit %d, failed %v", code, err, tc.code, tc.failed)
				}
				text := stdout
				if mode == "both" {
					if stdout != tc.stdout {
						t.Fatalf("stdout = %q, want %q", stdout, tc.stdout)
					}
					text = readText(t, textFile)
				}
				if text != "a.go\n" {
					t.Fatalf("text = %q", text)
				}
				if !strings.Contains(stderr, tc.stderr) || (tc.stderr == "") != (stderr == "") || len(stderr) > 400 {
					t.Fatalf("stderr = %q, want %q", stderr, tc.stderr)
				}
				stage := ""
				var defect *wrapcli.Defect
				if errors.As(err, &defect) {
					stage = defect.Stage
				}
				if stage != tc.defect {
					t.Fatalf("defect stage = %q, want %q", stage, tc.defect)
				}
			})
		}
	}
}

func readText(t *testing.T, file string) string {
	t.Helper()
	raw, err := os.ReadFile(file)
	if err != nil {
		t.Fatal(err)
	}
	return string(raw)
}

func TestUnreadableBatchKeepsTheOtherBatchesFindings(t *testing.T) {
	// Each target takes more than half the argv budget, so each gets its own batch.
	dir := filepath.Join(t.TempDir(), strings.Repeat("d", scanArgvByteBudget()*2/3))
	finding := func(name string) answer {
		return answer{`{"results":[{"check_id":"r.x","path":"/` + name + `","start":{"line":3}}],"errors":[]}`, 1}
	}
	textFile := filepath.Join(t.TempDir(), "console.txt")
	code, stdout, _, err := scan(t, map[string]answer{
		"first.go": finding("first.go"), "cut.go": {`{"results":[{"check`, 0}, "last.go": finding("last.go"),
	}, "--machine", "--text", textFile, filepath.Join(dir, "first.go"), filepath.Join(dir, "cut.go"), filepath.Join(dir, "last.go"))
	want := `{"file":"/first.go","line":3,"rule":"x"}` + "\n" + `{"file":"/last.go","line":3,"rule":"x"}` + "\n"
	if stdout != want {
		t.Fatalf("stdout = %q, want %q", stdout, want)
	}
	if text := readText(t, textFile); text != "first.go\ncut.go\nlast.go\n" {
		t.Fatalf("text = %q", text)
	}
	if code != 1 || !errors.Is(err, errMalformed) {
		t.Fatalf("want malformed batch, got exit %d, err %v", code, err)
	}
}

func TestInstalledOpengrepIsNotOurDefect(t *testing.T) {
	t.Setenv("TACKBOX_USE_INSTALLED", "1")
	_, _, _, err := scan(t, map[string]answer{"a.go": {"{}", 0}}, "--machine", filepath.Join(t.TempDir(), "a.go"))
	var defect *wrapcli.Defect
	if err == nil || errors.As(err, &defect) {
		t.Fatalf("want a local failure, got %#v", err)
	}
}
