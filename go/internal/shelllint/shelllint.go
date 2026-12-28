// Package shelllint uses the same shell grammar for findings and marker addresses.
package shelllint

import (
	"bytes"
	"cmp"
	"errors"
	"regexp"
	"slices"
	"strconv"
	"strings"

	"mvdan.cc/sh/v3/syntax"

	"github.com/nikitatsym/tackbox/go/internal/markers"
	"github.com/nikitatsym/tackbox/go/internal/wrapcli"
)

// Dialect accepts "bash" and "posix" as supplied in the file list.
func Dialect(name string) (syntax.LangVariant, error) {
	switch name {
	case "bash":
		return syntax.LangBash, nil
	case "posix":
		return syntax.LangPOSIX, nil
	}
	return 0, wrapcli.UsageError("unknown shell dialect " + strconv.Quote(name))
}

type uncheckedError struct {
	line   int
	reason string
}

func (e *uncheckedError) Error() string { return "File not checked: " + e.reason }

func parse(src []byte, dialect syntax.LangVariant) (*syntax.File, error) {
	// The parser skips NUL, but the marker inventory takes such a file for binary.
	if text, _, binary := bytes.Cut(src, []byte{0}); binary {
		return nil, &uncheckedError{bytes.Count(text, []byte{'\n'}) + 1, "it contains a NUL byte"}
	}
	parser := syntax.NewParser(syntax.Variant(dialect), syntax.KeepComments(true))
	file, err := parser.Parse(bytes.NewReader(src), "")
	var pos syntax.Pos
	var invalid syntax.ParseError
	var foreign syntax.LangError
	switch {
	case errors.As(err, &invalid):
		pos = invalid.Pos
	case errors.As(err, &foreign):
		pos = foreign.Pos
	default:
		return file, err
	}
	// The parser rejects some valid scripts too, so its diagnosis stays its own.
	return nil, &uncheckedError{int(pos.Line()), "parser error: " + strings.TrimPrefix(err.Error(), pos.String()+": ")}
}

// Prose before the key=value pairs makes the comment inert.
var directive = regexp.MustCompile(
	`^[ \t]*shellcheck[ \t]+(?:[A-Za-z-]+=(?:"[^"]*"|'[^']*'|[^\s"'])*[ \t]+)*disable=["']?(?:all|(?:SC)?[0-9])`)

// Check returns findings without a filename. SH001 alone means the file was not checked.
func Check(src []byte, dialect syntax.LangVariant) (findings []wrapcli.Finding, checked bool, err error) {
	file, err := parse(src, dialect)
	var unchecked *uncheckedError
	if errors.As(err, &unchecked) {
		return []wrapcli.Finding{{Line: unchecked.line, Rule: "SH001", Message: unchecked.Error()}}, false, nil
	}
	if err != nil {
		return nil, false, err
	}
	var comments []*syntax.Comment
	var ignored []*syntax.BinaryCmd
	for node := range syntax.Preorder(file) {
		switch node := node.(type) {
		case *syntax.Comment:
			comments = append(comments, node)
		case *syntax.BinaryCmd:
			if node.Op == syntax.OrStmt && alwaysSucceeds(node.Y) {
				ignored = append(ignored, node)
			}
		}
	}
	above := standalone(src, comments)
	for _, command := range ignored {
		findings = append(findings, above.judge(wrapcli.Finding{
			Line: int(command.Y.Pos().Line()), Rule: "SH002",
			Message: "Failure becomes success; handle it or approve a no-report marker above the command",
		}, command.Pos().Line(), markers.NoReport))
	}
	for _, comment := range comments {
		if directive.MatchString(comment.Text) {
			line := comment.Pos().Line()
			findings = append(findings, above.judge(wrapcli.Finding{
				Line: int(line), Rule: "SH003",
				Message: "Remove the directive or approve a check-skip marker above its line",
			}, line, markers.CheckSkip))
		}
	}
	slices.SortStableFunc(findings, func(a, b wrapcli.Finding) int { return cmp.Compare(a.Line, b.Line) })
	return findings, true, nil
}

func alwaysSucceeds(stmt *syntax.Stmt) bool {
	call, ok := stmt.Cmd.(*syntax.CallExpr)
	if !ok || stmt.Negated || len(stmt.Redirs) > 0 || len(call.Assigns) > 0 || len(call.Args) != 1 {
		return false
	}
	word := call.Args[0].Lit()
	return word == "true" || word == ":"
}

type commentLines map[uint]string

func standalone(src []byte, comments []*syntax.Comment) commentLines {
	lines := commentLines{}
	for _, comment := range comments {
		before := src[:comment.Pos().Offset()]
		indent := before[bytes.LastIndexByte(before, '\n')+1:]
		// The parser returns line 0 beyond its position limit.
		if line := comment.Pos().Line(); line > 0 && len(bytes.TrimLeft(indent, " \t")) == 0 {
			lines[line] = comment.Text
		}
	}
	return lines
}

// An intervening directive consumes check-skip but not no-report.
func (lines commentLines) judge(finding wrapcli.Finding, line uint, kind markers.Kind) wrapcli.Finding {
	for line--; ; line-- {
		text, ok := lines[line]
		if !ok || (kind == markers.CheckSkip && directive.MatchString(text)) {
			return finding
		}
		if found, _, ok := markers.ParseText(text); ok && found == kind {
			finding.Suppressed, finding.MarkerKind, finding.MarkerLine = true, kind.String(), int(line)
			return finding
		}
	}
}

// Comment is one comment with its `#`, at a byte offset and a 1-based line.
type Comment struct {
	Text  string `json:"text"`
	Start uint   `json:"start"`
	Line  uint   `json:"line"`
}

// Function is one declaration and its half-open byte range.
type Function struct {
	Name  string `json:"name"`
	Start uint   `json:"start"`
	End   uint   `json:"end"`
}

// Outline lists the comments and functions of a file in source order.
type Outline struct {
	Comments  []Comment  `json:"comments"`
	Functions []Function `json:"functions"`
}

// Outlined returns the outline of src, nil when src does not parse.
func Outlined(src []byte, dialect syntax.LangVariant) (*Outline, error) {
	file, err := parse(src, dialect)
	var unchecked *uncheckedError
	if errors.As(err, &unchecked) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	outline := &Outline{Comments: []Comment{}, Functions: []Function{}}
	for node := range syntax.Preorder(file) {
		switch node := node.(type) {
		case *syntax.Comment:
			outline.Comments = append(outline.Comments,
				Comment{Text: "#" + node.Text, Start: node.Pos().Offset(), Line: node.Pos().Line()})
		case *syntax.FuncDecl:
			outline.Functions = append(outline.Functions,
				Function{Name: node.Name.Value, Start: node.Pos().Offset(), End: node.End().Offset()})
		}
	}
	// A here-document's comments are visited before the one that trails its command.
	slices.SortFunc(outline.Comments, func(a, b Comment) int { return cmp.Compare(a.Start, b.Start) })
	return outline, nil
}
