# Hook protocol

The wire of `tackbox hook-protocol`, for hosts other than Claude Code. What
the decisions mean is in the [agent hook contract](agent-hook.md).

`tackbox hook-protocol` reads one JSON request on stdin and writes one JSON
decision on stdout. A pre request for a write that adds an approval line, and
its response:

```json
{"phase": "pre", "tool": "write",
 "targets": [{"path": "/repo/.tackbox/approvals", "op": "write",
              "expectedPresent": true,
              "content": "app/svc.py#run: no-report: the caller retries the whole batch\n"}]}
```

```json
{"decision": "ask", "reason": "approve suppression marker in .tackbox/approvals: app/svc.py#run: no-report: the caller retries the whole batch"}
```

A request that breaks any of these rules, or carries any other field, gets
exit `1` and no decision:

- `phase` is `pre` (before the tool runs, still refusable) or `post` (after it
  ran).
- `tool` is one of `edit`, `apply_patch`, or `write`; a text request (below)
  uses `bash`, `eval`, or `shell`.
- `targets` is a non-empty list; each target is one file mutation:
  - an absolute `path`, an `op` (`edit`, `write`, `delete`, or `move`), and a
    boolean `expectedPresent`: `true` for `edit` and `write`, `false` for
    `delete`. Each target selects its own repository;
  - a move is two targets with the same non-empty `moveId`, the source with
    `expectedPresent: false` and the destination with `true`; only move
    targets carry `moveId`;
  - `content`, the full new text, is required on a pre `write` target and
    allowed nowhere else; `""` is an empty file. `hostRewrites: true` next to
    it says the host would rewrite that text before writing (a gate file
    refuses it);
  - after the call, a landed `edit` or move destination may carry `added`
    (non-empty text fragments it inserted) or `addedLines` (1-based landed
    line numbers), not both; they narrow lint to those lines. A landed target
    with neither is linted whole. A removed source carries none of them;
  - a `write` request carries only `write` targets.

A host sends no request for a call that changed no file, and blocks or warns
by itself for a call whose files it cannot name.

A bash or eval call names no file. Before it runs, a host whose text for it
names a gate file, as the [agent hook contract](agent-hook.md#session-and-gates)
matches names, sends the text instead of targets:

```json
{"phase": "pre", "tool": "bash", "text": "echo 'app/svc.py: no-report: retried' >> .tackbox/approvals"}
```

- `tool` is `bash` or `eval` from a host whose write tool can ask (OMP), and
  `shell` from one that cannot (Codex); the refusal's remedy follows it. `eval`
  text is code: any gate file it names refuses it.
- `text` is the call's non-empty command or code. A text request is `pre`
  only and carries no `targets`; its response is `allow` or `block`, a `block`
  with `unverified` when tackbox could not run its shell parser. The text
  selects no repository: the answer is the same in every directory.

The response is `{"decision": ..., "reason": ...}`, with an
empty reason for `allow`. The decisions map the semantic outcomes: inactive and
allow give `allow`; approval-required gives `ask`; a violation gives `block`;
unverified gives `block` pre and `warn` post. A pre response is `allow`,
`ask`, or `block`; a post response is `allow`, `block`, or `warn`. Hosts must
make a post warning visible without turning a successful mutation into a
repeatable tool error. Whenever part of the verification did not complete, the
response also carries `unverified`, the text of that gap, even next to a
violation; hosts should show it to the user.
