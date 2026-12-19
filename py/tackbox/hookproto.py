"""The host-neutral hook protocol.

Hosts describe mutations as absolute event paths and precise target operations. The
policy core returns a closed semantic outcome; only this module maps it to the
host wire decisions.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

PRE = "pre"
POST = "post"

EDIT = "edit"
WRITE = "write"
DELETE = "delete"
MOVE = "move"
_OPERATIONS = frozenset({EDIT, WRITE, DELETE, MOVE})
# Text tools: OMP's bash and eval, and Codex's shell, which cannot ask the owner.
BASH = "bash"
EVAL = "eval"
SHELL = "shell"
_TEXT_TOOLS = frozenset({BASH, EVAL, SHELL})
_PROTOCOL_TOOLS = frozenset({"edit", "apply_patch", "write"}) | _TEXT_TOOLS
_REQUEST_FIELDS = frozenset({"phase", "tool", "targets"})
_TEXT_REQUEST_FIELDS = frozenset({"phase", "tool", "text"})
_TARGET_FIELDS = frozenset(
    {"path", "op", "expectedPresent", "moveId", "content", "hostRewrites", "added", "addedLines"}
)


class OutcomeKind(str, Enum):
    """Every semantic result the policy core may produce."""

    INACTIVE = "inactive"
    ALLOW = "allow"
    APPROVAL_REQUIRED = "approval-required"
    VIOLATION = "violation"
    UNVERIFIED = "unverified"


@dataclass(frozen=True)
class Outcome:
    """A semantic outcome with host-facing text where an action is needed.

    ``unverified`` is the verification gap hosts show the user: an unverified
    outcome's reason by default, and possible next to a policy result.
    """

    kind: OutcomeKind
    reason: str = ""
    unverified: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.kind, OutcomeKind):
            raise TypeError("outcome.kind must be an OutcomeKind")
        if not isinstance(self.reason, str):
            raise TypeError("outcome.reason must be a string")
        if not isinstance(self.unverified, str):
            raise TypeError("outcome.unverified must be a string")
        clean = self.kind in {OutcomeKind.INACTIVE, OutcomeKind.ALLOW}
        if clean and (self.reason or self.unverified):
            raise ValueError(f"{self.kind.value} outcome cannot carry a reason")
        if not clean and not self.reason:
            raise ValueError(f"{self.kind.value} outcome requires a reason")
        if self.kind is OutcomeKind.UNVERIFIED and not self.unverified:
            object.__setattr__(self, "unverified", self.reason)


@dataclass(frozen=True)
class Target:
    """One file mutation with its landed-presence contract.

    A move is represented twice when policy needs both paths: its source has
    ``expected_present=False`` and its destination has ``expected_present=True``.
    ``content`` is a pre write's full new text; ``host_rewrites`` says the host
    would change it before writing. ``added`` (text) or ``added_lines`` (landed
    1-based lines) narrow post lint; a landed target with neither is linted whole.
    """

    path: Path
    operation: str = EDIT
    expected_present: bool = True
    content: str | None = None
    host_rewrites: bool = False
    added: tuple[str, ...] = ()
    added_lines: tuple[int, ...] = ()
    move_id: str | None = None


@dataclass(frozen=True)
class Event:
    """One tool call in one phase. ``unknown`` is why the Claude adapter cannot
    name the call's files; it never comes over the wire. ``text`` is a pre bash
    or eval call's command or code, which names no target."""

    phase: str
    tool: str
    targets: tuple[Target, ...] = ()
    unknown: str | None = None
    text: str | None = None


@dataclass(frozen=True)
class WireDecision:
    decision: str
    reason: str = ""
    unverified: str = ""


class HookProtocolError(ValueError):
    """A hook request with an invalid phase or shape."""


def parse_request(payload: object) -> Event:
    """Validate one strict protocol request and build its event.

    A malformed host request is not weakened into a guessed mutation. Hosts that
    cannot name a call's files block or warn themselves; they send no request.
    """
    if not isinstance(payload, dict):
        raise HookProtocolError("hook request must be a JSON object")
    tool = payload.get("tool")
    text_call = isinstance(tool, str) and tool in _TEXT_TOOLS
    _no_extra_fields(payload, _TEXT_REQUEST_FIELDS if text_call else _REQUEST_FIELDS, "hook request")
    phase = payload.get("phase")
    if phase not in (PRE, POST):
        raise HookProtocolError(f"phase must be {PRE!r} or {POST!r}, got {phase!r}")
    if not isinstance(tool, str) or tool not in _PROTOCOL_TOOLS:
        raise HookProtocolError(
            f"tool must be one of {sorted(_PROTOCOL_TOOLS)!r}, got {tool!r}"
        )
    if text_call:
        return _text_event(payload, phase, tool)
    raw_targets = payload.get("targets")
    if not isinstance(raw_targets, list) or not raw_targets:
        raise HookProtocolError("targets must be a non-empty list")
    targets = tuple(_target(raw, index, phase) for index, raw in enumerate(raw_targets))
    if tool == WRITE and any(target.operation != WRITE for target in targets):
        raise HookProtocolError("write requests can carry only write targets")
    _validate_move_pairs(targets)
    return Event(phase=phase, tool=tool, targets=targets)


def _text_event(payload: dict[str, object], phase: str, tool: str) -> Event:
    """A bash, eval, or shell call: its text, checked before it runs."""
    if phase != PRE:
        raise HookProtocolError(f"{tool} requests are pre only")
    text = payload.get("text")
    if not isinstance(text, str) or not text:
        raise HookProtocolError(f"{tool} requests require a non-empty string text")
    return Event(phase=phase, tool=tool, text=text)


def _no_extra_fields(raw: dict[str, object], allowed: frozenset[str], label: str) -> None:
    extra = sorted(key for key in raw if key not in allowed)
    if extra:
        raise HookProtocolError(f"{label} carries unknown fields {extra!r}")


def _validate_move_pairs(targets: tuple[Target, ...]) -> None:
    pairs: dict[str, list[Target]] = {}
    for target in targets:
        if target.operation == MOVE:
            assert target.move_id is not None
            pairs.setdefault(target.move_id, []).append(target)
    for move_id, pair in pairs.items():
        sources = [target for target in pair if not target.expected_present]
        destinations = [target for target in pair if target.expected_present]
        if len(pair) != 2 or len(sources) != 1 or len(destinations) != 1:
            raise HookProtocolError(
                f"move pair {move_id!r} must name one source and one destination"
            )
        if sources[0].path == destinations[0].path:
            raise HookProtocolError(f"move pair {move_id!r} cannot use one path twice")


def wire_decision(outcome: Outcome, phase: str) -> WireDecision:
    """Map a semantic outcome to the protocol decision wire."""
    if phase not in (PRE, POST):
        raise ValueError(f"unsupported hook phase {phase!r}")
    if outcome.kind in {OutcomeKind.INACTIVE, OutcomeKind.ALLOW}:
        return WireDecision("allow")
    if outcome.kind is OutcomeKind.APPROVAL_REQUIRED:
        decision = "ask"
    elif outcome.kind is OutcomeKind.VIOLATION:
        decision = "block"
    elif outcome.kind is OutcomeKind.UNVERIFIED:
        decision = "block" if phase == PRE else "warn"
    else:
        raise AssertionError(f"unhandled outcome kind {outcome.kind!r}")
    return WireDecision(decision, outcome.reason, outcome.unverified)


def render_decision(outcome: Outcome, phase: str) -> str:
    """Render the one-line JSON response for a semantic outcome."""
    decision = wire_decision(outcome, phase)
    body = {"decision": decision.decision, "reason": decision.reason}
    if decision.unverified:
        body["unverified"] = decision.unverified
    return json.dumps(body)


def _target(raw: object, index: int, phase: str) -> Target:
    label = f"targets[{index}]"
    if not isinstance(raw, dict):
        raise HookProtocolError(f"{label} must be an object")
    _no_extra_fields(raw, _TARGET_FIELDS, label)
    path = raw.get("path")
    if not isinstance(path, str) or not path:
        raise HookProtocolError(f"{label}.path must be a non-empty string")
    target_path = Path(path)
    if not target_path.is_absolute():
        raise HookProtocolError(f"{label}.path must be absolute, got {path!r}")
    label = f"{label} {path}"
    operation = raw.get("op")
    if not isinstance(operation, str) or operation not in _OPERATIONS:
        raise HookProtocolError(
            f"{label}: op must be one of {sorted(_OPERATIONS)!r}, got {operation!r}"
        )
    expected_present = raw.get("expectedPresent")
    if type(expected_present) is not bool:
        raise HookProtocolError(f"{label}: expectedPresent must be a boolean")
    if operation in {EDIT, WRITE} and not expected_present:
        raise HookProtocolError(f"{label}: op {operation!r} requires expectedPresent=true")
    if operation == DELETE and expected_present:
        raise HookProtocolError(f"{label}: op 'delete' requires expectedPresent=false")
    move_id = raw.get("moveId")
    if operation == MOVE:
        if not isinstance(move_id, str) or not move_id:
            raise HookProtocolError(f"{label}: a move target requires a non-empty moveId")
    elif "moveId" in raw:
        raise HookProtocolError(f"{label}: only move targets can carry moveId")
    content = None
    if "content" in raw:
        content = raw["content"]
        if not isinstance(content, str):
            raise HookProtocolError(f"{label}: content must be a string")
        if phase != PRE or operation != WRITE:
            raise HookProtocolError(f"{label}: only a pre write target carries content")
    elif phase == PRE and operation == WRITE:
        raise HookProtocolError(f"{label}: a pre write target requires its content")
    host_rewrites = raw.get("hostRewrites", False)
    if type(host_rewrites) is not bool:
        raise HookProtocolError(f"{label}: hostRewrites must be a boolean")
    if "hostRewrites" in raw and content is None:
        raise HookProtocolError(f"{label}: hostRewrites requires content")
    added = _added(raw, label)
    added_lines = _added_lines(raw, label)
    if added and added_lines:
        raise HookProtocolError(f"{label}: added and addedLines are mutually exclusive")
    if (added or added_lines) and (phase != POST or operation == WRITE or not expected_present):
        raise HookProtocolError(
            f"{label}: only a landed post edit or move destination carries added or addedLines"
        )
    return Target(
        path=target_path,
        operation=operation,
        expected_present=expected_present,
        content=content,
        host_rewrites=host_rewrites,
        added=added,
        added_lines=added_lines,
        move_id=move_id,
    )


def _added(raw: dict[str, object], label: str) -> tuple[str, ...]:
    if "added" not in raw:
        return ()
    value = raw["added"]
    if not isinstance(value, list) or not value or any(not isinstance(s, str) or not s for s in value):
        raise HookProtocolError(f"{label}: added must be a non-empty list of non-empty strings")
    return tuple(value)


def _added_lines(raw: dict[str, object], label: str) -> tuple[int, ...]:
    if "addedLines" not in raw:
        return ()
    value = raw["addedLines"]
    if not isinstance(value, list) or not value or any(type(n) is not int or n < 1 for n in value):
        raise HookProtocolError(f"{label}: addedLines must be a non-empty list of positive integers")
    return tuple(value)
