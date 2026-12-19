// Package shellsyntax reports the simple commands of Bash text, and whether
// the text holds anything else, for tackbox's shell gate
// (py/tackbox/textgate.py); the gate decides, this package only parses.
package shellsyntax

import (
	"encoding/json"
	"strings"

	"mvdan.cc/sh/v3/syntax"
)

// Redirect is one redirection: its operator and target word.
type Redirect struct {
	Op   string `json:"op"`
	Word string `json:"word"`
}

// Command is one simple command: its words, without the assignments before
// them, and its redirections.
type Command struct {
	Words  []string   `json:"words"`
	Redirs []Redirect `json:"redirs"`
}

// Reply is a parsed text: its simple commands in source order and whether it
// is Simple, or Err, why it does not parse. Simple text has no parameter or
// arithmetic expansion, command or process substitution, extended glob, or
// here-document, and no command but simple ones in lists and pipelines; plain
// globs, tildes and braces stay in its words.
type Reply struct {
	Commands []Command
	Simple   bool
	Err      error
}

// MarshalJSON writes {"commands": [...], "simple": bool}, or {"error": "line:column: why"}.
func (r Reply) MarshalJSON() ([]byte, error) {
	if r.Err != nil {
		return json.Marshal(map[string]string{"error": r.Err.Error()})
	}
	return json.Marshal(map[string]any{"commands": r.Commands, "simple": r.Simple})
}

// Parse reads Bash text.
func Parse(text string) Reply {
	file, err := syntax.NewParser(syntax.Variant(syntax.LangBash)).Parse(strings.NewReader(text), "")
	if err != nil {
		return Reply{Err: err}
	}
	reply := Reply{Commands: []Command{}, Simple: true}
	syntax.Walk(file, func(node syntax.Node) bool {
		switch node := node.(type) {
		case *syntax.Stmt:
			switch node.Cmd.(type) {
			case nil, *syntax.CallExpr:
				reply.Commands = append(reply.Commands, command(node))
			case *syntax.BinaryCmd:
				// A list or pipeline: its operands are statements of their own.
			default:
				reply.Simple = false
			}
		case *syntax.Redirect:
			if node.Hdoc != nil {
				reply.Simple = false
			}
		case *syntax.ParamExp, *syntax.CmdSubst, *syntax.ArithmExp, *syntax.ProcSubst, *syntax.ExtGlob:
			reply.Simple = false
		}
		return true
	})
	return reply
}

func command(stmt *syntax.Stmt) Command {
	out := Command{Words: []string{}, Redirs: []Redirect{}}
	if call, ok := stmt.Cmd.(*syntax.CallExpr); ok {
		for _, arg := range call.Args {
			out.Words = append(out.Words, literal(arg))
		}
	}
	for _, redirect := range stmt.Redirs {
		out.Redirs = append(out.Redirs, Redirect{Op: redirect.Op.String(), Word: literal(redirect.Word)})
	}
	return out
}

// literal is a word's text without its quote characters; backslashes stay.
func literal(word *syntax.Word) string {
	var out strings.Builder
	syntax.Walk(word, func(node syntax.Node) bool {
		switch node := node.(type) {
		case *syntax.Lit:
			out.WriteString(node.Value)
		case *syntax.SglQuoted:
			out.WriteString(node.Value)
		}
		return true
	})
	return out.String()
}
