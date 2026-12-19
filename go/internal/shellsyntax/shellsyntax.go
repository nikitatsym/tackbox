// Package shellsyntax reports the structure of Bash text that tackbox's shell
// gate classifies (py/tackbox/textgate.py): every command, nested ones
// included, with its words, assignments, and redirections. A word comes as its
// value with quoting removed, and a word whose value is unknown also as it is
// written; the gate decides, this package only parses.
package shellsyntax

import (
	"encoding/json"
	"slices"
	"strings"

	"mvdan.cc/sh/v3/syntax"
)

// Expansion stands in a word's text for each expansion, and in its source for
// each nested command: its value is unknown and may start or end a path
// component.
const Expansion = "/"

// Command kinds: a simple command, a [[ ]] test, and every other command,
// whose words are its own (loop items, case patterns, declarations), not those
// of the commands it holds.
const (
	Call  = "call"
	Test  = "test"
	Other = "other"
)

// Word is one shell word.
type Word struct {
	Text   string `json:"text"`
	Static bool   `json:"static"` // no expansion of any kind
	Exec   bool   `json:"exec"`   // an expansion runs a command: $( ), backquotes, ${ ;}, <( ), >( )
	// Source is a word that is not static as written, each nested command cut
	// to Expansion: a name written in a parameter expansion or an ANSI-C
	// quote may be what the word expands to. Nested commands come on their own.
	Source string `json:"source,omitempty"`
}

// Assign is a variable assignment before a simple command's name.
type Assign struct {
	Name  string `json:"name"`
	Plain bool   `json:"plain"` // NAME=word: no index, array, or append
	Words []Word `json:"words"`
}

// Redirect is one redirection; Body is a here-document's text.
type Redirect struct {
	Op   string `json:"op"`
	Word Word   `json:"word"`
	Body *Word  `json:"body,omitempty"`
}

// Command is one command and the redirections on it.
type Command struct {
	Kind    string     `json:"kind"`
	Words   []Word     `json:"words"`
	Assigns []Assign   `json:"assigns"`
	Redirs  []Redirect `json:"redirs"`
}

// Reply is a parsed text: its commands in source order and how many functions
// it declares, or Err, why it does not parse.
type Reply struct {
	Commands  []Command
	Functions int
	Err       error
}

// MarshalJSON writes {"commands": [...], "functions": n}, or {"error": "line:column: why"}.
func (r Reply) MarshalJSON() ([]byte, error) {
	if r.Err != nil {
		return json.Marshal(map[string]string{"error": r.Err.Error()})
	}
	return json.Marshal(map[string]any{"commands": r.Commands, "functions": r.Functions})
}

// Parse reads Bash text.
func Parse(text string) Reply {
	file, err := syntax.NewParser(syntax.Variant(syntax.LangBash)).Parse(strings.NewReader(text), "")
	if err != nil {
		return Reply{Err: err}
	}
	p := projector{src: text}
	reply := Reply{Commands: []Command{}}
	syntax.Walk(file, func(node syntax.Node) bool {
		switch node := node.(type) {
		case *syntax.Stmt:
			reply.Commands = append(reply.Commands, p.command(node))
		case *syntax.FuncDecl:
			reply.Functions++
		}
		return true
	})
	return reply
}

// projector turns the nodes of one parsed text into Commands.
type projector struct {
	src string
}

func (p projector) command(stmt *syntax.Stmt) Command {
	out := Command{Kind: Other, Words: []Word{}, Assigns: []Assign{}, Redirs: []Redirect{}}
	switch cmd := stmt.Cmd.(type) {
	case nil:
		out.Kind = Call
	case *syntax.CallExpr:
		out.Kind = Call
		for _, arg := range cmd.Args {
			out.Words = append(out.Words, p.word(arg, unquoted))
		}
		for _, assign := range cmd.Assigns {
			out.Assigns = append(out.Assigns, Assign{
				Name:  assign.Name.Value,
				Plain: !assign.Append && assign.Index == nil && assign.Array == nil,
				Words: p.ownWords(assign),
			})
		}
	case *syntax.TestClause:
		out.Kind = Test
		out.Words = p.ownWords(cmd)
	default:
		out.Words = p.ownWords(cmd)
	}
	for _, redirect := range stmt.Redirs {
		out.Redirs = append(out.Redirs, p.redirection(redirect))
	}
	return out
}

// ownWords collects the words under node, leaving out those of nested commands.
func (p projector) ownWords(node syntax.Node) []Word {
	words := []Word{}
	syntax.Walk(node, func(child syntax.Node) bool {
		switch child := child.(type) {
		case *syntax.Stmt:
			return false
		case *syntax.Word:
			words = append(words, p.word(child, unquoted))
			return false
		}
		return true
	})
	return words
}

func (p projector) redirection(redirect *syntax.Redirect) Redirect {
	out := Redirect{Op: redirect.Op.String(), Word: p.word(redirect.Word, unquoted)}
	if redirect.Hdoc != nil {
		escapes := hereDocument
		if quoted(redirect.Word) {
			escapes = raw
		}
		body := p.word(redirect.Hdoc, escapes)
		out.Body = &body
	}
	return out
}

// quoted reports whether a here-document delimiter is quoted, which keeps the
// body unexpanded.
func quoted(delimiter *syntax.Word) bool {
	for _, part := range delimiter.Parts {
		switch part := part.(type) {
		case *syntax.SglQuoted, *syntax.DblQuoted:
			return true
		case *syntax.Lit:
			if strings.Contains(part.Value, `\`) {
				return true
			}
		}
	}
	return false
}

// quoting is the context of a literal: which characters a backslash escapes.
type quoting int

const (
	unquoted     quoting = iota // every character
	doubleQuoted                // $ ` " \ and newline
	hereDocument                // $ ` \ and newline
	raw                         // none: a quoted here-document's body
)

func (q quoting) escapes(c byte) bool {
	switch q {
	case unquoted:
		return true
	case doubleQuoted:
		return strings.IndexByte("$`\"\\\n", c) >= 0
	case hereDocument:
		return strings.IndexByte("$`\\\n", c) >= 0
	}
	return false
}

func (p projector) word(w *syntax.Word, escapes quoting) Word {
	out := Word{Static: true}
	var text strings.Builder
	for _, part := range w.Parts {
		out.part(&text, part, escapes)
	}
	out.Text = text.String()
	if !out.Static {
		out.Source = p.source(w)
	}
	return out
}

// source is w as written, each nested command cut to Expansion.
func (p projector) source(w *syntax.Word) string {
	var commands []syntax.Node
	syntax.Walk(w, func(node syntax.Node) bool {
		switch node.(type) {
		case *syntax.CmdSubst, *syntax.ProcSubst:
			commands = append(commands, node)
			return false
		}
		return true
	})
	slices.SortFunc(commands, func(a, b syntax.Node) int { return int(a.Pos().Offset()) - int(b.Pos().Offset()) })
	var out strings.Builder
	at := w.Pos().Offset()
	for _, nested := range commands {
		out.WriteString(p.src[at:nested.Pos().Offset()])
		out.WriteString(Expansion)
		at = nested.End().Offset()
	}
	out.WriteString(p.src[at:w.End().Offset()])
	return out.String()
}

func (w *Word) part(text *strings.Builder, part syntax.WordPart, escapes quoting) {
	switch part := part.(type) {
	case *syntax.Lit:
		text.WriteString(unescape(part.Value, escapes))
	case *syntax.SglQuoted:
		if part.Dollar && strings.Contains(part.Value, `\`) {
			w.expansion(text, part)
			return
		}
		text.WriteString(part.Value)
	case *syntax.DblQuoted:
		for _, inner := range part.Parts {
			w.part(text, inner, doubleQuoted)
		}
	case *syntax.ExtGlob:
		text.WriteString(part.Op.String() + part.Pattern.Value + ")")
	default:
		w.expansion(text, part)
	}
}

func (w *Word) expansion(text *strings.Builder, part syntax.WordPart) {
	w.Static = false
	text.WriteString(Expansion)
	syntax.Walk(part, func(node syntax.Node) bool {
		switch node.(type) {
		case *syntax.CmdSubst, *syntax.ProcSubst:
			w.Exec = true
			return false
		}
		return true
	})
}

// unescape removes the backslashes that quote a character in its context; a
// quoted newline is a line continuation and leaves nothing.
func unescape(value string, escapes quoting) string {
	if escapes == raw || !strings.Contains(value, `\`) {
		return value
	}
	var out strings.Builder
	for i := 0; i < len(value); i++ {
		c := value[i]
		if c != '\\' || i+1 == len(value) || !escapes.escapes(value[i+1]) {
			out.WriteByte(c)
			continue
		}
		next := value[i+1]
		i++
		if next != '\n' {
			out.WriteByte(next)
		}
	}
	return out.String()
}
