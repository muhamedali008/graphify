"""Resolve Roblox ``require(<instance>)`` calls to the module's file.

A Roblox require names an instance in the game tree (``script.Parent.Helper``,
``ReplicatedStorage.Shared.Coins``), not a Lua module path. Rojo's
``default.project.json`` says which folder backs which part of that tree.
"""
from __future__ import annotations

import functools
import json
import os
from pathlib import Path
from typing import Any

from graphify.extractors.base import _read_text, active_scan_root
from graphify.extractors.bash import _safe_to_probe

_SERVICES = frozenset({
    "Lighting", "Players", "ReplicatedFirst", "ReplicatedStorage", "ServerScriptService",
    "ServerStorage", "SoundService", "StarterGui", "StarterPack", "StarterPlayer", "Workspace",
})
_CHILD_METHODS = frozenset({"WaitForChild", "FindFirstChild", "GetService"})
_SUFFIXES = (".luau", ".lua", "/init.luau", "/init.lua")

_Mount = tuple[tuple[str, ...], str]


def _string_value(node: Any, source: bytes) -> str | None:
    if node is None or node.type != "string":
        return None
    content = node.child_by_field_name("content")
    return _read_text(content, source) if content is not None else None


def _bound_names(scope: Any, source: bytes) -> set[str]:
    """The parameters or loop variables that *scope* itself introduces."""
    if scope.type in ("function_definition", "function_declaration"):
        names = scope.child_by_field_name("parameters")
    elif scope.type == "for_statement":
        names = scope.child_by_field_name("clause")
        if names is not None and names.type == "for_generic_clause":
            names = names.named_children[0]
    else:
        return set()
    if names is None:
        return set()
    # The Lua grammar parses a typed `name: Type` as an ERROR holding the name.
    nodes = names.children_by_field_name("name") + [
        child for error in names.children if error.type == "ERROR" for child in error.children
    ]
    return {_read_text(node, source) for node in nodes if node.type == "identifier"}


def _local_value(identifier: Any, source: bytes) -> Any:
    """The expression last assigned to *identifier* in the blocks around it."""
    name = _read_text(identifier, source)
    scope = identifier.parent
    while scope is not None:
        found = None
        previous = None
        for child in scope.children:
            if child.end_byte > identifier.start_byte:
                break
            # `local x: T = v` parses as an ERROR and then `T = v`.
            typed, previous = previous == "ERROR", child.type
            if child.type == "variable_declaration":
                assignments = child.named_children
            elif child.type == "assignment_statement" and not typed:
                assignments = [child]
            else:
                continue
            for assignment in assignments:
                if assignment.type != "assignment_statement" or len(assignment.named_children) != 2:
                    continue
                names, values = assignment.named_children
                for target, value in zip(names.named_children, values.named_children):
                    if _read_text(target, source) == name:
                        found = value
        if found is not None:
            return found
        body = scope.child_by_field_name("body")
        # A loop header still sees the outer name; only the body sees the new one.
        if (body is not None and identifier.start_byte >= body.start_byte
                and name in _bound_names(scope, source)):
            return scope  # A parameter or loop variable: value unknown.
        scope = scope.parent
    return None


def roblox_instance_path(expr: Any, source: bytes) -> list[str] | None:
    """``script.Parent.Helper`` -> ``["script", "Parent", "Helper"]``.

    Paths into the game tree start with ``game``. None when *expr* is not a
    statically known instance path.
    """
    parts: list[str] = []
    while expr is not None:
        if expr.type == "identifier":
            name = _read_text(expr, source)
            value = _local_value(expr, source)
            if value is not None:
                expr = value
                continue
            if name in ("script", "game"):
                return [name, *reversed(parts)]
            if name in _SERVICES:
                return ["game", name, *reversed(parts)]
            return None
        if expr.type == "dot_index_expression":
            part = _read_text(expr.child_by_field_name("field"), source)
            expr = expr.child_by_field_name("table")
        elif expr.type == "bracket_index_expression":
            part = _string_value(expr.child_by_field_name("field"), source)
            expr = expr.child_by_field_name("table")
        elif expr.type == "function_call":
            callee = expr.child_by_field_name("name")
            args = expr.child_by_field_name("arguments")
            if (callee is None or callee.type != "method_index_expression" or args is None
                    or not args.named_children
                    or _read_text(callee.child_by_field_name("method"), source) not in _CHILD_METHODS):
                return None
            part = _string_value(args.named_children[0], source)
            expr = callee.child_by_field_name("table")
        else:
            return None
        if not part:
            return None
        parts.append(part)
    return None


def _stays_in_root(path: Path, root: Path | None) -> bool:
    """True when *path* can be stat-ed without following a symlink out of *root*.

    Links are read, never followed: on Windows even resolving one that targets
    a UNC share contacts that host (GHSA-g6c9-j4vm-mwq4).
    """
    if not _safe_to_probe(path, root):
        return False
    if root is None:
        return True
    base = os.path.abspath(root)
    here = base
    pending = list(reversed(Path(os.path.abspath(path)).relative_to(base).parts))
    links = 0
    while pending:
        part = pending.pop()
        # `here` holds no links, so its lexical parent is its real one.
        step = os.path.dirname(here) if part == ".." else os.path.join(here, part)
        if not _safe_to_probe(Path(step), Path(base)):
            return False
        if not os.path.islink(step):
            here = step
            continue
        links += 1
        try:
            link = Path(os.readlink(step))
            if link.anchor:
                link = link.relative_to(base)
                here = base
        except (OSError, ValueError):
            return False
        if links > 40:  # the usual OS limit on chained links
            return False
        pending.extend(reversed(link.parts))
    return True


def _scan_root(script: Path) -> Path | None:
    """The scan root spelled the way *script* is.

    The active root is resolved, so under a symlinked root every in-tree path
    would otherwise look like an escape.
    """
    root = active_scan_root()
    if root is None or _safe_to_probe(script, root):
        return root
    return next((folder for folder in script.parents if folder.resolve() == root), root)


@functools.lru_cache(maxsize=32)
def _read_mounts(project: str, mtime_ns: int) -> tuple[_Mount, ...]:
    """(instance path, folder or file) pairs of a Rojo project, deepest first."""
    try:
        tree = json.loads(Path(project).read_text(encoding="utf-8-sig"))["tree"]
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return ()
    mounts: list[_Mount] = []
    pending: list[tuple[tuple[str, ...], Any]] = [((), tree)]
    while pending:
        instance, node = pending.pop()
        if not isinstance(node, dict):
            continue
        path = node.get("$path")
        if isinstance(path, dict):
            path = path.get("optional")
        if isinstance(path, str):
            mounts.append((instance, os.path.normpath(os.path.join(os.path.dirname(project), path))))
        pending.extend(((*instance, key), child) for key, child in node.items() if not key.startswith("$"))
    return tuple(sorted(mounts, key=lambda mount: len(mount[0]), reverse=True))


def _rojo_mounts(start: Path, root: Path | None) -> tuple[_Mount, ...]:
    for folder in (start, *start.parents):
        project = folder / "default.project.json"
        if not _safe_to_probe(project, root):
            break
        if not _stays_in_root(project, root):
            continue
        try:
            return _read_mounts(str(project), project.stat().st_mtime_ns)
        except OSError:
            continue
    return ()


def _module_file(base: Path, root: Path | None) -> Path | None:
    for candidate in (base, *(Path(f"{base}{suffix}") for suffix in _SUFFIXES)):
        if (candidate.suffix in (".lua", ".luau") and _stays_in_root(candidate, root)
                and candidate.is_file()):
            return candidate
    return None


def _walk(start: tuple[str, ...], steps: list[str]) -> tuple[str, ...] | None:
    here = list(start)
    for step in steps:
        if step != "Parent":
            here.append(step)
        elif here:
            here.pop()
        else:
            return None
    return tuple(here)


def resolve_roblox_module(parts: list[str], str_path: str) -> Path | None:
    """The file behind an instance path required from *str_path*, if it exists."""
    if any("/" in part or "\\" in part or part == ".." for part in parts):
        return None
    script = Path(str_path)
    root = _scan_root(script)
    # Rojo turns `Shop/init.luau` into the instance `Shop`.
    own = script.parent if script.name.split(".")[0] == "init" else script.with_suffix("")
    mounts = _rojo_mounts(script.parent, root)
    steps = parts[1:]

    if parts[0] == "script":
        target = _walk(own.parts, steps)
        if target:
            found = _module_file(Path(*target), root)
            if found is not None:
                return found
        # Not on disk that way: the path may cross into another mounted folder.
        start = next(
            ((*instance, *own.relative_to(folder).parts)
             for instance, folder in mounts if own.is_relative_to(folder)),
            None,
        )
        if start is None:
            return None
    else:
        start = ()

    target = _walk(start, steps)
    if target is None:
        return None
    for instance, folder in mounts:
        if target[:len(instance)] == instance:
            found = _module_file(Path(folder, *target[len(instance):]), root)
            if found is not None:
                return found
    if mounts or len(target) < 2:
        return None
    # No Rojo project: look for folders named like the instances. The service
    # may be left out only while a folder and a module name still remain.
    for names in (target, target[1:]):
        if len(names) >= 2:
            for folder in script.parents:
                if not _safe_to_probe(folder, root):
                    break
                found = _module_file(folder.joinpath(*names), root)
                if found is not None:
                    return found
    return None
