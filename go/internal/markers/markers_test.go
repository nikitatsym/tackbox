package markers

import (
	"go/ast"
	"strings"
	"testing"
)

func TestReasonLengthCountsCharacters(t *testing.T) {
	const word = "\u0443\u043f\u0430\u043b\u043e"
	for _, c := range []struct {
		name, reason string
		want         bool
	}{
		{"9 ASCII", "too short", false},
		{"10 ASCII", "shared-css", true},
		{"5 Cyrillic", word, false},
		{"9 Cyrillic", strings.Repeat("\u0436", 9), false},
		{"10 Cyrillic", word + word, true},
		{"9 mixed", "CI: " + word, false},
		{"10 mixed", "CI: " + word + "!", true},
		{"9 Cyrillic in spaces", " \t" + strings.Repeat("\u0436", 9) + " \u00a0 ", false},
		{"10 with an inner space", word + " " + word[2:], true},
		{"spaces only", strings.Repeat(" ", 12), false},
	} {
		text := " no-report: " + c.reason
		if _, _, ok := ParseText(text); ok != c.want {
			t.Errorf("%s: ParseText accepts: %v, want %v", c.name, ok, c.want)
		}
		if _, ok := Parse(&ast.Comment{Text: "//" + text}); ok != c.want {
			t.Errorf("%s: Parse accepts: %v, want %v", c.name, ok, c.want)
		}
	}
}
