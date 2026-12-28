# Agent hook

The contract of `tackbox hook` (Claude Code) and `tackbox hook-protocol`
(every other host; its wire is in [hook-protocol.md](hook-protocol.md)), and
the npm adapters that run them. Installation per host is in the
[README](../README.md#agent-hook).

## Session and gates

The rules wire into a coding agent's edit loop through one shared core:
approval gates, diff-scoped lint, and session approvals debt have the same
semantics whichever host drives them. Session means each target worktree's
difference from HEAD, including staged changes and untracked files; it is not
a snapshot taken when the agent starts. Without a commit, the whole tree is
added. Existing committed debt is left to `dev.py check` and CI; dirty debt
already present when an agent starts still belongs to the hook session.

An import that stays unused until a later edit is reported on its added line.
Add the import and its use in one edit when possible; do not delete a needed
import to silence the finding.

- **Post-edit** re-lints touched files (Go: their package). A finding on
  added lines or session approvals debt in a touched file becomes a tool
  error carrying the findings. The mutation has already landed; this is
  not a block or rollback. Debt includes a new uncovered marker, a new
  orphaned approval, and an approval whose marker was deleted.
  Writes and pure deletions lint the whole file. A linter that fails, or
  cannot start because its engine or toolchain is unavailable, does not stop
  the others; it is reported next to any finding or debt, never hidden by it.
  The same holds for each Go module of a multi-module repository. A parse
  failure in Python, JS, TS, Svelte, shell or PowerShell is reported even
  outside the added lines: the parser could not check the file.
  A post event that cannot be verified reports three facts: the mutation may
  already have landed, why verification did not complete, and that the
  mutation must not be repeated before `dev.py check`. OMP appends that
  warning to the model-facing tool result without changing a successful tool
  state. Claude Code writes it to user-visible PostToolUse stderr with exit 1,
  so it is not model-visible.
- **Approvals** are asked for a new `.tackbox/approvals` or
  `.tackbox/reporters` line, a positive exclusion line in any `.gitattributes`,
  an edit of an attribute-excluded file, and deleting or moving the root
  `dev.py`. Removing a gate line is free, as are `=false`, `-attr`, and other
  non-exclusion `.gitattributes` lines; one call that adds several gated lines
  draws one all-or-nothing ask.
- **Gate files** (`.tackbox/approvals`, `.tackbox/reporters`, any
  `.gitattributes`, in any letter case, also through a symlink) require a
  full replacement or a new file. The hook compares trimmed lines by count
  and shows the additions as written, with the repository path. A partial
  edit, deletion or move blocks the whole call. OMP also lets an agent
  [ask for one marker](#asking-for-one-marker) without sending the manifest.
- **Bash and eval** name no file, so the hook reads their text before they
  run: a hint on literal names, not a security boundary. A gate name counts
  as a whole path component in any letter case: `.tackbox/approvals`,
  `.tackbox/reporters`, the `.tackbox` directory itself (as the last
  component, before a glob such as `.tackbox/*`, or followed by `.`
  components such as `.tackbox/.`), and `.gitattributes` in any directory.
  `backup.gitattributes`, `.gitattributes.orig`, `.tackbox/approvals.bak`,
  and other files inside `.tackbox` are not gate files. The text is matched
  as free text, where any character but an ASCII letter or digit, `_`, `.`,
  `~`, `+`, or `-` ends a component, so eval code that opens
  `file@.gitattributes` names `.gitattributes`. Eval code that names one is
  refused whatever it does. Shell text that names one is parsed as Bash with
  `mvdan.cc/sh` (erclint's `-shell-syntax` mode) and passes only when the
  whole text is plain reads:
  - every command is `cat`, `head`, `tail`, `grep`, `rg`, `wc`, `diff`,
    `cmp`, `ls`, `stat`, `test`, or `[`, or git `diff`, `log`, `show`,
    `blame`, `status`, `ls-files`, `add`, or `commit` without `--output`,
    after any global options, in lists (`;`, `&&`, `||`) and pipes;
  - no word holds a parameter expansion (`$x`, `${x}`), a command
    substitution (`$( )`, backquotes), an arithmetic expansion (`$(( ))`),
    a process substitution (`<( )`), or an extended glob (`@( )`), and
    there is no here-document; other expansions pass, such as a glob
    (`*.py`), a tilde (`~`), and braces (`{a,b}`);
  - no redirection but `<` names a gate file.

  Text of only simple commands in lists and pipes, with none of that
  dynamic syntax and no here-document, that is not all plain reads is
  refused only for the gate files its words name, each word read as a file
  name: a component then ends only where a path, a glob, an option value, or
  a program token does, so `echo x > file@.gitattributes` passes. Anything
  else that names one is refused, text that does not parse included; a
  parser that cannot run blocks the call as unverified. The reason names the
  host's remedy, the file's full new text through the write tool. The text
  names no repository, so the check applies in every directory,
  repositories without tackbox included. Removing a gate line stays free
  through the write tool; through the shell it is refused like any other
  write.
- **Not seen before a call**: a write that reaches a gate file without naming
  it (a glob, a recursive search-and-replace, `git checkout`, `git apply`, a
  script file, a name built at run time such as `$dir.gitattributes`), a name
  split by quotes or escapes inside it (`.git''attributes`) or joined to `-`,
  `+`, or `~` (`${f:-.gitattributes}`), programs a reader or git runs from its
  options or configuration (`rg --pre`, a pager, an external diff, hooks), a
  reader the same text redirects through `PATH`, a path through `..` inside
  `.tackbox` (`.tackbox/x/../approvals`), shell writes into excluded files
  (generators run there), removing the root `dev.py` through the shell, and
  files written by tools a host adapter does not enumerate. `dev.py check` and
  CI judge the resulting tree: they check that markers and manifest lines
  agree, not that the owner approved them. Only the ask before a file-tool
  edit and OMP's request for one marker show the owner a gate change.
- An unclassifiable file mutation or a failed policy dependency blocks
  before it can run; it is never weakened into an approval prompt.
  Session approvals debt also blocks an edit if any target in that repository
  is outside its repair set: whole files of the debt's markers or unresolvable
  files, files referenced by orphaned entries, and `.tackbox/approvals`.
  A multi-file edit with one unrelated target in an indebted repository is
  refused as a whole. Repairing debt in repository A while editing clean
  repository B is permitted; A's debt does not restrict B's targets. The
  existing approval gates still apply to every permitted repair.

Each explicit file target discovers its own Git worktree from its resolved path,
using the nearest existing parent for new files and deleted paths. The session
`cwd` only resolves relative host paths; it does not select repository policy.
Cross-repository edits and moves check every affected worktree and produce one
indivisible pre decision. All approval reasons and blockers remain visible, with
repository paths identifying multi-worktree results. A blocked or unverified
target prevents the entire pre mutation; post results check only targets that
the host reports as landed.

A target outside any Git worktree, or in a worktree without a root `dev.py`,
is inactive: the hook allows it. A discovery failure (git missing, an
unreadable parent, a corrupt Git config) makes the target unverified instead,
and an explicit file mutation the hook cannot classify fails closed even when
the session starts outside Git.

## Exit codes

- **hook** - `0` a no-op, a clean event, or a JSON pre decision (an
  approval prompt or a refusal before an unrelated edit); `1` a
  non-blocking infra error (unreadable stdin, a git failure); `2` a
  PostToolUse finding on edited lines, a non-compiling Go package, or
  session approvals debt in a touched file.
- **hook-protocol** - `0` whenever a decision was written, whatever the
  decision says (it rides the JSON on stdout, never the exit code); `1` and
  no decision for unreadable stdin or a request the
  [wire](hook-protocol.md) rejects.

## Claude Code

`tackbox-claude-hook`, from the npm package, filters Claude Code's events
before `tackbox hook`. Wire it once, globally, in `~/.claude/settings.json`:

```json
{
  "hooks": {
    "PreToolUse": [
      {"matcher": "Edit|Write|MultiEdit|Bash",
       "hooks": [{"type": "command", "command": "tackbox-claude-hook"}]}
    ],
    "PostToolUse": [
      {"matcher": "Edit|Write|MultiEdit",
       "hooks": [{"type": "command", "command": "tackbox-claude-hook",
                  "timeout": 120}]}
    ]
  }
}
```

The filter decodes each event and runs `tackbox hook` through the pinned wheel
([README](../README.md#agent-hook)) for every `Edit`, `Write`, and
`MultiEdit` event, and for a `Bash` call before it runs whose command names a
gate file. Every other event, a Bash command that names none included, is
allowed without starting Python. A matched event it cannot decode is denied
before a call and reported after it (exit `1`); input that is not a JSON
object exits `2`, which blocks a call. Before a call, the core's answer passes
through when it is silence with exit `0` (allow) or one `ask` or `deny`
decision; a core that cannot start, exits otherwise, or prints anything else
denies the call. After a call, the core's answer comes back unchanged, and a
core that cannot start warns.

## Codex

Codex exposes its canonical file mutation as `apply_patch`. Wire the npm
adapter once, globally, in `~/.codex/hooks.json`:

```json
{
  "hooks": {
    "PreToolUse": [
      {"matcher": "apply_patch|Bash",
       "hooks": [{"type": "command",
                  "command": "tackbox-codex-hook"}]}
    ],
    "PostToolUse": [
      {"matcher": "apply_patch",
       "hooks": [{"type": "command",
                  "command": "tackbox-codex-hook",
                  "timeout": 120}]}
    ]
  }
}
```

The adapter converts Codex's patch payload to `tackbox hook-protocol`, run
through the pinned wheel ([README](../README.md#agent-hook)).
Before a patch, any non-allow decision blocks. A gate file added whole is
checked on its exact text: blocked with the reason when a line needs approval.
An update, move, or delete of a gate file is refused; the owner edits it by
hand. After a patch, the patch's added rows narrow lint, verified
findings replace the tool result, and an unverified decision adds
model-visible context that the mutation may already have landed and must not
be repeated.

Codex reports shell commands, code-mode nested calls included, as `Bash`; code
mode itself has no file access. A command whose text names a gate file is
checked before it runs and blocked with the reason when it may write one; the
owner edits that file by hand. A command that names none starts no check.

## Oh My Pi

The extension runs `tackbox hook-protocol` for each edit, through the pinned
wheel ([README](../README.md#agent-hook)). It names an edit's files, move
destinations included, with the running OMP's own inspector for the edit mode
OMP resolves for that call from its settings and the current model. If those
helpers cannot load, every `edit` and `write` is blocked until tackbox
supports that OMP.

- An `edit` that names a gate file is blocked before it runs, the whole call:
  read the file raw, keep its unrelated lines, and replace it with `write`.
  An edit in which OMP's parser finds no file is blocked with that reason, to
  fix the edit input.
- A `write` of a gate file that adds gated lines, an edit of an excluded file,
  and a root `dev.py` removal ask once before the call runs. The dialog starts
  on No and has no tackbox timeout. Only Yes runs the call. Without a UI or a
  confirmation dialog the call is blocked, including in subagents. A gate-file
  `write` is also blocked if OMP would strip line prefixes (`12:`, a `[path#TAG]`
  header): read the file raw and send its clean text. The hook misses malformed
  tags (`[f#XY]`) that OMP's hashline mode also strips. Format-on-write and ACP
  client rewrites happen after the ask and are not simulated.
- Post-edit lint covers the lines the edit added, from the before and after
  text OMP reports. Where OMP keeps no such text (files over 32,768
  characters, some multi-file results), the whole file is linted.
- A verified post violation becomes a tool error carrying the findings, which
  keeps the agent in-loop on them. The user sees each one as an OMP
  notification.
- An unverified pre event blocks, including a check that does not answer
  within 20 seconds. An unverified post event keeps the tool's own result and
  adds the warning described under Post-edit. OMP receives one final reply,
  not a stream: if it times out while a tool is downloading or a check is
  running, it cannot show partial findings. Run `dev.py check` for the result.
- Every unverified event, and every verification gap that accompanies a
  finding, is shown to the user as an OMP notification at once.
- A session without a UI, such as a subagent, notifies through the last
  session in the same OMP process that had one, prefixed with the agent's
  name. Without such a session it shows nothing; the text still reaches the
  model.
- A `bash` or `eval` call whose text names a gate file is checked before it
  runs, as under Bash and eval above, and blocked with the reason when it may
  write one. Text that names none starts no check. Neither runs targeted lint.
- Internal URLs (`local://`, `xd://` and other tool devices) and paths into
  common archive and database files (`app.zip:member`, `data.sqlite:table`)
  are opaque: they run neither approvals checks nor targeted lint. A path into
  another archive type is checked as a file and may ask needlessly.
- Other tools that write files, MCP tools included, are not enumerated by this
  extension; review their diff and run `dev.py check`.
- When OMP cannot say which files a failed edit landed, the hook keeps the
  host's error and skips targeted lint; run `dev.py check`. A write that
  failed midway, where some files may have landed, is an unverified post
  event.

### Asking for one marker

After writing a marker, call `tackbox_approve` with the source `path` and
1-based `line`. Do not ask in chat first. The main session shows the owner
who asked (including a subagent), the worktree, nearby code, the suppressed
finding and the proposed manifest line. A completed check may have no verdict;
the question says so. No question opens if the check fails, the file is
excluded, the marker is missing, unused or already covered, or the main
session has no UI.

- **Approve** adds one line to `.tackbox/approvals`. `commit.draft()` attributes
  it to the requester; nothing is committed. A change to the marked file or the
  count of matching approvals invalidates the answer. Identical markers in one
  scope share a count, so the question shows every occurrence.
- **Deny** or dismissal leaves the manifest unchanged but the marker in place.
  Fix the code and remove the marker. [Session debt](#session-and-gates) blocks
  unrelated edits in the worktree until the new marker is approved or removed.

In OMP's terminal, **Enter can approve** with an empty field or after selecting
Approve with the arrow keys. Typing a message and pressing Enter instead can
deny the request while the main agent is busy or leave it open when idle.
With `tools.approvalKeys: strict`, Enter is disabled in this window. Use
Ctrl+Q to approve or Escape to deny.
To remove lines or approve several at once, use `write` as above.
