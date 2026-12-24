from pathlib import Path

import pytest

from graphify.build import build_from_json
from graphify.extract import extract


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _import_edges(result: dict) -> set[tuple[str, str, str]]:
    return {
        (edge["source"], edge["target"], edge["relation"])
        for edge in result["edges"]
        if edge["relation"] == "imports"
    }


def test_lua_bare_require_emits_import_edge(tmp_path):
    """A bare `require("mod")` statement (no assignment) is the common
    Neovim-config idiom and must produce the same `imports` edge as the
    assigned form (#3320)."""
    _write(tmp_path / "init.lua", 'require("config.lazy")\n')
    _write(tmp_path / "config.lazy.lua", "-- lazy\n")

    result = extract(
        [tmp_path / "init.lua", tmp_path / "config.lazy.lua"],
        root=tmp_path,
        cache_root=tmp_path,
        parallel=False,
    )

    assert ("init", "config_lazy", "imports") in _import_edges(result)


def test_lua_assigned_require_still_emits_import_edge(tmp_path):
    """Positive control: `local x = require("mod")` must keep working exactly
    as it did before (#3320)."""
    _write(tmp_path / "init.lua", 'local ok = require("config.lazy")\n')
    _write(tmp_path / "config.lazy.lua", "-- lazy\n")

    result = extract(
        [tmp_path / "init.lua", tmp_path / "config.lazy.lua"],
        root=tmp_path,
        cache_root=tmp_path,
        parallel=False,
    )

    assert ("init", "config_lazy", "imports") in _import_edges(result)


def test_lua_multiple_bare_requires_each_emit_an_import_edge(tmp_path):
    """The realistic Neovim `init.lua` shape: several bare requires, one per
    line, each need their own `imports` edge (#3320)."""
    _write(
        tmp_path / "init.lua",
        'require("config.options")\nrequire("config.keymaps")\n',
    )
    _write(tmp_path / "config.options.lua", "-- options\n")
    _write(tmp_path / "config.keymaps.lua", "-- keymaps\n")

    result = extract(
        [
            tmp_path / "init.lua",
            tmp_path / "config.options.lua",
            tmp_path / "config.keymaps.lua",
        ],
        root=tmp_path,
        cache_root=tmp_path,
        parallel=False,
    )

    edges = _import_edges(result)
    assert ("init", "config_options", "imports") in edges
    assert ("init", "config_keymaps", "imports") in edges


def test_lua_bare_require_resolves_lua_directory_layout(tmp_path):
    """The standard `lua/config/lazy.lua` layout, not just the flattened
    filename from the original repro, must resolve for a bare require — and
    resolve to the real `lua/config/lazy.lua` node, not just to some
    `imports` edge with any target (#3320)."""
    _write(tmp_path / "init.lua", 'require("config.lazy")\n')
    _write(tmp_path / "lua" / "config" / "lazy.lua", "-- lazy\n")

    result = extract(
        [tmp_path / "init.lua", tmp_path / "lua" / "config" / "lazy.lua"],
        root=tmp_path,
        cache_root=tmp_path,
        parallel=False,
    )

    graph = build_from_json(result)
    assert graph.has_edge("init", "lua_config_lazy")
    assert graph["init"]["lua_config_lazy"]["relation"] == "imports"


def test_lua_bare_require_without_parens_single_quotes(tmp_path):
    """`require 'mod'` (no parens) is valid Lua and must be treated the same
    as the parenthesized bare form (#3320)."""
    _write(tmp_path / "init.lua", "require 'config.lazy'\n")
    _write(tmp_path / "config.lazy.lua", "-- lazy\n")

    result = extract(
        [tmp_path / "init.lua", tmp_path / "config.lazy.lua"],
        root=tmp_path,
        cache_root=tmp_path,
        parallel=False,
    )

    assert ("init", "config_lazy", "imports") in _import_edges(result)


def test_lua_non_require_call_still_recurses_into_its_callback(tmp_path):
    """A plain (non-`require`) Lua call must still be walked into: a
    `local function` declared inside a callback passed to it (the
    `vim.keymap.set`/`vim.defer_fn` idiom) must still be discovered. The
    bare-require fix must not treat every Lua call like a require and skip
    its children (#3320)."""
    _write(
        tmp_path / "init.lua",
        'vim.keymap.set("n", "x", function()\n'
        "  local function inner() end\n"
        "end)\n",
    )

    result = extract([tmp_path / "init.lua"], root=tmp_path, cache_root=tmp_path, parallel=False)

    node_ids = {node["id"] for node in result["nodes"]}
    assert "init_inner" in node_ids
    contains_edges = {
        (edge["source"], edge["target"])
        for edge in result["edges"]
        if edge["relation"] == "contains"
    }
    assert ("init", "init_inner") in contains_edges


def test_lua_method_style_require_is_not_an_import(tmp_path):
    """`foo.require("mod")` / `bar:require("mod")` call something named
    `require` on a table/object, not the global `require` builtin — the
    bare-call check must not mistake a method-style call for a real
    module import (#3320)."""
    _write(tmp_path / "mod.lua", "-- mod\n")
    _write(tmp_path / "init.lua", 'foo.require("mod")\nbar:require("mod")\n')

    result = extract(
        [tmp_path / "init.lua", tmp_path / "mod.lua"],
        root=tmp_path,
        cache_root=tmp_path,
        parallel=False,
    )

    assert not _import_edges(result)


def test_lua_bare_require_without_parens_double_quotes(tmp_path):
    """`require "mod"` (no parens, double quotes) is valid Lua and must be
    treated the same as the parenthesized bare form (#3320)."""
    _write(tmp_path / "init.lua", 'require "config.lazy"\n')
    _write(tmp_path / "config.lazy.lua", "-- lazy\n")

    result = extract(
        [tmp_path / "init.lua", tmp_path / "config.lazy.lua"],
        root=tmp_path,
        cache_root=tmp_path,
        parallel=False,
    )

    assert ("init", "config_lazy", "imports") in _import_edges(result)


def _roblox_edges(tmp_path: Path, files: dict[str, str]) -> set[tuple[str, str]]:
    paths = [_write(tmp_path / name, text) for name, text in files.items()]
    scripts = [path for path in paths if path.suffix in (".lua", ".luau")]
    result = extract(scripts, root=tmp_path, cache_root=tmp_path, parallel=False)
    return {(source, target) for source, target, _ in _import_edges(result)}


_ROJO_PROJECT = """{"name": "game", "tree": {
  "$className": "DataModel",
  "ReplicatedStorage": {"Shared": {"$path": "src/shared"}},
  "ServerScriptService": {"Server": {"$path": "src/server"}}
}}"""

_COINS = "local Coins = {}\nreturn Coins\n"


@pytest.mark.parametrize(
    "code",
    [
        "local Helper = require(script.Parent.Helper)\n",
        'local Helper = require(script.Parent:WaitForChild("Helper"))\n',
        'local Helper = require(script.Parent["Helper"])\n',
        "local Helper: Helper = require(script.Parent.Helper)\n",
        "local Helper = require(script.Parent.Helper) :: any\n",
        "local folder = script.Parent\nlocal Helper = require(folder.Helper)\n",
        "require(script.Parent.Helper)\n",
    ],
)
def test_roblox_script_relative_require(tmp_path, code):
    edges = _roblox_edges(
        tmp_path,
        {"src/server/Main.server.luau": code, "src/server/Helper.luau": _COINS},
    )
    assert edges == {("src_server_main_server", "src_server_helper")}


@pytest.mark.parametrize(
    "code",
    [
        "local Coins = require(ReplicatedStorage.Shared.Coins)\n",
        'local RS = game:GetService("ReplicatedStorage")\nlocal Coins = require(RS.Shared.Coins)\n',
        "local Coins = require(game.ReplicatedStorage.Shared.Coins)\n",
        'local RS = game:GetService("ReplicatedStorage")\n'
        'local Shared = RS:WaitForChild("Shared", 5)\n'
        "local Coins = require(Shared.Coins)\n",
        # Crosses from one Rojo mount to another through the game tree.
        "local Coins = require(script.Parent.Parent.Parent.ReplicatedStorage.Shared.Coins)\n",
    ],
)
def test_roblox_service_require_uses_rojo_project(tmp_path, code):
    edges = _roblox_edges(
        tmp_path,
        {
            "default.project.json": _ROJO_PROJECT,
            "src/server/Main.server.luau": code,
            "src/shared/Coins.luau": _COINS,
            # Same name elsewhere must not win over the mapped folder.
            "src/server/Coins.luau": _COINS,
        },
    )
    assert edges == {("src_server_main_server", "src_shared_coins")}


def test_roblox_service_require_without_rojo_uses_folder_names(tmp_path):
    edges = _roblox_edges(
        tmp_path,
        {
            "ServerScriptService/Main.server.lua": "local C = require(ReplicatedStorage.Shared.Coins)\n",
            "ReplicatedStorage/Shared/Coins.lua": _COINS,
        },
    )
    assert edges == {("serverscriptservice_main_server", "replicatedstorage_shared_coins")}


def test_roblox_init_module_is_its_folder(tmp_path):
    """Rojo turns `Shop/init.luau` into the instance `Shop`."""
    edges = _roblox_edges(
        tmp_path,
        {
            "src/Shop/init.luau": "local P = require(script.Prices)\nlocal U = require(script.Parent.Util)\n",
            "src/Shop/Prices.luau": _COINS,
            "src/Util/init.luau": "local Shop = require(script.Parent.Shop)\n",
        },
    )
    assert edges == {
        ("src_shop_init", "src_shop_prices"),
        ("src_shop_init", "src_util_init"),
        ("src_util_init", "src_shop_init"),
    }


def test_roblox_unresolved_or_escaping_require_emits_no_edge(tmp_path):
    _write(tmp_path / "outside" / "Secret.luau", _COINS)
    edges = _roblox_edges(
        tmp_path / "game",
        {
            "default.project.json": '{"tree": {"ReplicatedStorage": {"$path": "../outside"}}}',
            "src/Main.luau": "local A = require(ReplicatedStorage.Secret)\n"
            "local B = require(script.Parent.Missing)\n"
            'local C = require(script.Parent["../../outside/Secret"])\n',
        },
    )
    assert edges == set()


def test_roblox_require_under_symlinked_root(tmp_path):
    _write(tmp_path / "real" / "src" / "Main.luau", "local H = require(script.Parent.Helper)\n")
    _write(tmp_path / "real" / "src" / "Helper.luau", _COINS)
    link = tmp_path / "link"
    try:
        link.symlink_to(tmp_path / "real", target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable")
    files = [link / "src" / "Main.luau", link / "src" / "Helper.luau"]
    result = extract(files, root=link, cache_root=tmp_path, parallel=False)
    assert ("src_main", "src_helper", "imports") in _import_edges(result)


def test_roblox_require_uses_last_assignment_of_a_reassigned_local(tmp_path):
    edges = _roblox_edges(
        tmp_path,
        {
            "src/Main.luau": "local folder = script.Parent.Old\nfolder = script.Parent.New\n"
            "local M = require(folder.Mod)\n",
            "src/Old/Mod.luau": _COINS,
            "src/New/Mod.luau": _COINS,
        },
    )
    assert edges == {("src_main", "src_new_mod")}


@pytest.mark.parametrize(
    "opening",
    [
        "connect(function(folder)",
        "connect(function(folder: Folder, index: number)",
        "for _, folder in ipairs(list) do",
        "for folder = 1, 2 do",
    ],
)
def test_roblox_require_ignores_an_outer_local_shadowed_by_a_parameter(tmp_path, opening):
    closing = "end)" if opening.startswith("connect") else "end"
    edges = _roblox_edges(
        tmp_path,
        {
            "src/Main.luau": "local folder = script.Parent.New\n"
            f"{opening}\n\tlocal M = require(folder.Mod)\n{closing}\n",
            "src/New/Mod.luau": _COINS,
        },
    )
    assert ("src_main", "src_new_mod") not in edges


def test_roblox_require_in_a_loop_header_still_sees_the_outer_local(tmp_path):
    edges = _roblox_edges(
        tmp_path,
        {
            "src/Main.luau": "local folder = script.Parent.New\n"
            "for _, folder in ipairs(require(folder.Mod)) do\nend\n",
            "src/New/Mod.luau": _COINS,
        },
    )
    assert edges == {("src_main", "src_new_mod")}


@pytest.mark.parametrize("linked", ["default.project.json", "src/shared", "src/shared/Coins.luau"])
def test_roblox_require_never_follows_a_symlink_out_of_the_scan_root(tmp_path, monkeypatch, linked):
    """Following one is enough to leak SMB credentials when it targets a UNC share."""
    game = tmp_path / "game"
    _write(tmp_path / "outside" / "default.project.json", _ROJO_PROJECT)
    _write(tmp_path / "outside" / "src" / "shared" / "Coins.luau", _COINS)
    main = _write(game / "src/server/Main.luau", "local C = require(ReplicatedStorage.Shared.Coins)\n")
    if linked != "default.project.json":
        _write(game / "default.project.json", _ROJO_PROJECT)
    link = game / linked
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        link.symlink_to(tmp_path / "outside" / linked)
    except OSError:
        pytest.skip("symlinks unavailable")

    followed = []
    for name in ("stat", "is_file"):
        real = getattr(Path, name)

        def spy(self, *args, _real=real, **kwargs):
            if self.is_relative_to(link):
                followed.append(self)
            return _real(self, *args, **kwargs)

        monkeypatch.setattr(Path, name, spy)
    result = extract([main], root=game, cache_root=tmp_path / "cache", parallel=False)
    assert _import_edges(result) == set()
    assert followed == []


def test_roblox_require_rejects_a_link_that_passes_through_an_outside_link(tmp_path):
    """`evil/../Secret.luau` is the parent of evil's target, not a sibling of evil."""
    game = tmp_path / "game"
    main = _write(game / "Main.luau", "local L = require(script.Parent.Link)\n")
    _write(tmp_path / "outside" / "Secret.luau", _COINS)
    (tmp_path / "outside" / "deep").mkdir()
    try:
        (game / "evil").symlink_to(tmp_path / "outside" / "deep", target_is_directory=True)
        (game / "Link.luau").symlink_to(Path("evil") / ".." / "Secret.luau")
    except OSError:
        pytest.skip("symlinks unavailable")
    result = extract([main], root=game, cache_root=tmp_path / "cache", parallel=False)
    assert _import_edges(result) == set()


def test_roblox_require_follows_a_symlink_inside_the_scan_root(tmp_path):
    _write(tmp_path / "real" / "Helper.luau", _COINS)
    _write(tmp_path / "src" / "Main.luau", "local H = require(script.Parent.lib.Helper)\n")
    try:
        (tmp_path / "src" / "lib").symlink_to(Path("..") / "real", target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable")
    files = [tmp_path / "src" / "Main.luau", tmp_path / "src" / "lib" / "Helper.luau"]
    result = extract(files, root=tmp_path, cache_root=tmp_path / "cache", parallel=False)
    assert len(_import_edges(result)) == 1


@pytest.mark.parametrize("project", ["not json", "[]", '{"tree": {"A": {"$path": 5}}}'])
def test_roblox_malformed_rojo_project_is_ignored(tmp_path, project):
    edges = _roblox_edges(
        tmp_path,
        {
            "default.project.json": project,
            "src/Main.luau": "local H = require(script.Parent.Helper)\n",
            "src/Helper.luau": _COINS,
        },
    )
    assert edges == {("src_main", "src_helper")}


def test_lua_plain_require_unchanged_next_to_roblox_names(tmp_path):
    """A quoted name is always a Lua module path, even if it looks like Roblox."""
    edges = _roblox_edges(
        tmp_path,
        {
            "main.lua": 'local a = require("script.util")\nlocal b = require "pkg.b"\n',
            "script/util.lua": _COINS,
            "pkg/b/init.lua": _COINS,
        },
    )
    assert edges == {("main", "script_util"), ("main", "pkg_b_init")}
