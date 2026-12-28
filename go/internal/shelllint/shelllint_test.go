package shelllint

import (
	"fmt"
	"slices"
	"strings"
	"testing"

	"mvdan.cc/sh/v3/syntax"
)

func check(t *testing.T, src string, dialect syntax.LangVariant) []string {
	t.Helper()
	findings, _, err := Check([]byte(src), dialect)
	if err != nil {
		t.Fatal(err)
	}
	var got []string
	for _, finding := range findings {
		item := fmt.Sprintf("%d %s", finding.Line, finding.Rule)
		if finding.Suppressed {
			item += fmt.Sprintf(" %s@%d", finding.MarkerKind, finding.MarkerLine)
		}
		got = append(got, item)
	}
	return got
}

func TestIgnoredFailures(t *testing.T) {
	for src, want := range map[string][]string{
		"deploy || true\n":                          {"1 SH002"},
		"deploy || :\n":                             {"1 SH002"},
		"! a | b || true &\n":                       {"1 SH002"},
		"if a || true; then b; fi\n":                {"1 SH002"},
		"a \\\n  --all \\\n  || true\n":             {"3 SH002"},
		"a ||\n  # why\n  true\n":                   {"3 SH002"},
		"x=$(a || true)\n":                          {"1 SH002"},
		"cat <<EOF\n$(a || true)\nEOF\n":            {"2 SH002"},
		"cat <<'EOF'\n$(a || true)\nEOF\n":          nil,
		"echo 'a || true' # a || true\n":            nil,
		"a && true\n":                               nil,
		"a || exit 1\n":                             nil,
		"a || ! true\n":                             nil,
		"a || true >log\n":                          nil,
		"a || X=1 true\n":                           nil,
		"a || true now\n":                           nil,
		"a || : \"${x:=default}\"\n":                nil,
		"a || 'true'\n":                             nil,
		"a || (true)\n":                             nil,
		"a || { log; true; }\n":                     nil,
		"[[ a || true ]]\n":                         nil,
		"rc=0; a || rc=$?; ((x || 1)); true || a\n": nil,
	} {
		if got := check(t, src, syntax.LangBash); !slices.Equal(got, want) {
			t.Errorf("%q: got %q, want %q", src, got, want)
		}
	}
}

func TestDirectives(t *testing.T) {
	for src, want := range map[string][]string{
		"# shellcheck disable=SC2086\n":                            {"1 SH003"},
		"  #shellcheck disable=2086,SC2155\n":                      {"1 SH003"},
		"#\t shellcheck\tdisable=all # reason\n":                   {"1 SH003"},
		"# shellcheck disable=\"SC2086\"\n":                        {"1 SH003"},
		"# shellcheck shell=sh disable=SC2086\n":                   {"1 SH003"},
		"# shellcheck source=\"a b\" disable=SC2086\n":             {"1 SH003"},
		"f() { # shellcheck disable=SC2086\n  a\n}\n":              {"1 SH003"},
		"cat <<EOF\n$(\n# shellcheck disable=SC2086\na)\nEOF\n":    {"3 SH003"},
		"cat <<'EOF'\n# shellcheck disable=SC2086\nEOF\n":          nil,
		"echo '# shellcheck disable=SC2086'\n":                     nil,
		"echo a#shellcheck disable=SC2086\n":                       nil,
		"# shellcheck enable=all\n# shellcheck source=/dev/null\n": nil,
		"# prose shellcheck disable=SC2086\n":                      nil,
		"# shellcheck because disable=SC2086\n":                    nil,
		"# ShellCheck disable=SC2086\n":                            nil,
		"# shellcheck disable=\n":                                  nil,
	} {
		if got := check(t, src, syntax.LangBash); !slices.Equal(got, want) {
			t.Errorf("%q: got %q, want %q", src, got, want)
		}
	}
}

func TestMarkers(t *testing.T) {
	for _, c := range []struct {
		name, src string
		want      []string
	}{
		{"above the whole command", "f() {\n  # no-report: cleanup is best effort\n  a |\n    b || true\n}\n",
			[]string{"4 SH002 no-report@2"}},
		{"anywhere in the block", "# no-report: cleanup is best effort\n# and the next run repeats it\na || true\n",
			[]string{"3 SH002 no-report@1"}},
		{"crlf", "# no-report: cleanup is best effort\r\na || true\r\n", []string{"2 SH002 no-report@1"}},
		{"inside a substitution", "x=$(\n  # no-report: cleanup is best effort\n  a || true)\n",
			[]string{"3 SH002 no-report@2"}},
		{"blank line", "# no-report: cleanup is best effort\n\na || true\n", []string{"3 SH002"}},
		{"trailing comment", "b # no-report: cleanup is best effort\na || true\n", []string{"2 SH002"}},
		{"between the operands", "a ||\n  # no-report: cleanup is best effort\n  true\n", []string{"3 SH002"}},
		{"short reason", "# no-report: todo\na || true\n", []string{"2 SH002"}},
		{"9 Cyrillic characters", "# no-report: " + strings.Repeat("\u0436", 9) + "\na || true\n", []string{"2 SH002"}},
		{"10 Cyrillic characters", "# no-report: " + strings.Repeat("\u0436", 10) + "\na || true\n",
			[]string{"2 SH002 no-report@1"}},
		{"other kind", "# check-skip: cleanup is best effort\na || true\n", []string{"2 SH002"}},
		{"text in a here-document", "cat <<EOF\n# no-report: cleanup is best effort\n$(a || true)\nEOF\n",
			[]string{"3 SH002"}},
		{"native ignore", "# shellcheck disable=all\na || true\n", []string{"1 SH003", "2 SH002"}},
		{"directive", "# check-skip: the variable holds options\n# shellcheck disable=SC2086\na $x\n",
			[]string{"2 SH003 check-skip@1"}},
		{"one directive each", "# check-skip: the variable holds options\n# shellcheck disable=SC2086\n# shellcheck disable=SC2155\na\n",
			[]string{"2 SH003 check-skip@1", "3 SH003"}},
		{"both kinds in one block", "# no-report: cleanup is best effort\n# check-skip: the variable holds options\n# shellcheck disable=SC2086\na $x || true\n",
			[]string{"3 SH003 check-skip@2", "4 SH002 no-report@1"}},
	} {
		if got := check(t, c.src, syntax.LangBash); !slices.Equal(got, c.want) {
			t.Errorf("%s: got %q, want %q", c.name, got, c.want)
		}
	}
}

func TestUncheckedFilesFollowTheDialect(t *testing.T) {
	const marker = "# no-report: cleanup is best effort\n"
	for _, c := range []struct {
		src         string
		bash, posix []string
	}{
		{marker + "if a; then\n  b || true\n", []string{"2 SH001"}, []string{"2 SH001"}},
		{"a\necho 'b\n", []string{"2 SH001"}, []string{"2 SH001"}},
		{"a |\n", []string{"1 SH001"}, []string{"1 SH001"}},
		{"a\n[[ -f b ]]\n", nil, []string{"2 SH001"}},
		{"a=(1 2)\n", nil, []string{"1 SH001"}},
		{"cat <<<a\n", nil, []string{"1 SH001"}},
		{"f() { local x=1; }\n. ./lib.sh\n", nil, nil},
		{marker + "a || true # \x00\n", []string{"2 SH001"}, []string{"2 SH001"}},
	} {
		for dialect, want := range map[syntax.LangVariant][]string{syntax.LangBash: c.bash, syntax.LangPOSIX: c.posix} {
			if got := check(t, c.src, dialect); !slices.Equal(got, want) {
				t.Errorf("%v %q: got %q, want %q", dialect, c.src, got, want)
			}
		}
	}
}

func TestUncheckedFileMessage(t *testing.T) {
	for _, c := range []struct {
		src  string
		line int
		want string
	}{
		{"a\nif b; then\n  c || true\n", 2, "File not checked: parser error: `if` statement must end with `fi`"},
		{"a\n[[ b ]]\n", 2,
			"File not checked: parser error: `[[ ]]` tests are a bash/mksh/zsh feature; tried parsing as posix"},
		{"a || true\n# \xcf\xf0\n", 2, "File not checked: parser error: invalid UTF-8 encoding"},
		{"a || true\n\x00\n", 2, "File not checked: it contains a NUL byte"},
	} {
		findings, checked, err := Check([]byte(c.src), syntax.LangPOSIX)
		if err != nil || checked || len(findings) != 1 || findings[0].Line != c.line || findings[0].Message != c.want {
			t.Errorf("%q: got %+v, checked %v, err %v; want only line %d: %s", c.src, findings, checked, err, c.line, c.want)
		}
	}
}

func TestOutlineAddressesPhysicalBytes(t *testing.T) {
	src := "#!/bin/bash\r\n# \u043f\r\nouter() {\r\n  function inner-one { :; } # one\r\n  # two\r\n}\r\n" +
		"cat <<EOF # three\r\n$( # four\r\na)\r\nEOF\r\n"
	outline, err := Outlined([]byte(src), syntax.LangBash)
	if err != nil {
		t.Fatal(err)
	}
	var got []string
	for _, comment := range outline.Comments {
		if text := src[comment.Start:][:len(comment.Text)]; text != comment.Text {
			t.Errorf("comment %q starts at %q", comment.Text, text)
		}
		got = append(got, fmt.Sprintf("%d %s", comment.Line, comment.Text))
	}
	for _, function := range outline.Functions {
		got = append(got, function.Name+": "+src[function.Start:function.End])
	}
	want := []string{
		"1 #!/bin/bash", "2 # \u043f", "4 # one", "5 # two", "7 # three", "8 # four",
		"outer: outer() {\r\n  function inner-one { :; } # one\r\n  # two\r\n}",
		"inner-one: function inner-one { :; }",
	}
	if !slices.Equal(got, want) {
		t.Errorf("got  %q\nwant %q", got, want)
	}
	if outline, err := Outlined([]byte("f() {\n"), syntax.LangBash); outline != nil || err != nil {
		t.Errorf("a broken text has outline %+v, err %v", outline, err)
	}
}
