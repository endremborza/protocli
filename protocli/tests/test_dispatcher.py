import shutil
import subprocess
import sys
import types
import typing

import pytest

from protocli import (
    FILE_COMPLETION,
    FILES,
    Command,
    Complete,
    Dispatcher,
    Flag,
    _build_parser,
    _unwrap_annotation,
)


def test_unwrap_annotation() -> None:
    assert _unwrap_annotation(int) == (int, None, None)
    assert _unwrap_annotation(typing.Literal["a", "b"]) == (str, ["a", "b"], None)
    assert _unwrap_annotation(typing.Optional[int]) == (int, None, None)
    assert _unwrap_annotation(str | None) == (str, None, None)

    c = Complete(["a"])
    assert _unwrap_annotation(typing.Annotated[int, c]) == (int, None, c)
    assert _unwrap_annotation(typing.Optional[typing.Annotated[int, c]]) == (
        int,
        None,
        c,
    )
    assert _unwrap_annotation(typing.Annotated[int, "unrelated"]) == (int, None, None)


def test_literal_and_complete_are_exclusive() -> None:
    def fn(
        mode: typing.Annotated[typing.Literal["a", "b"], Complete(["c"])],
    ) -> None: ...

    with pytest.raises(TypeError, match="exclusive"):
        _unwrap_annotation(typing.get_type_hints(fn, include_extras=True)["mode"])
    with pytest.raises(TypeError, match="exclusive"):
        _build_parser("prog", fn)


def test_complete_never_constrains_the_parser() -> None:
    def fn(name: typing.Annotated[str, Complete(["known"])]) -> None: ...

    assert _build_parser("prog", fn).parse_args(["stranger"]).name == "stranger"


def test_parser_shapes() -> None:
    def fn(
        name: str,
        opt: str | None = None,
        *files: str,
        force: bool = False,
        n: int = 5,
        mode: typing.Literal["a", "b"] = "a",
    ) -> None: ...

    parser = _build_parser("prog", fn)
    ns = parser.parse_args(["x", "y", "f1", "f2", "--force", "--n", "7", "--mode", "b"])
    assert (ns.name, ns.opt, ns.files) == ("x", "y", ["f1", "f2"])
    assert (ns.force, ns.n, ns.mode) == (True, 7, "b")
    ns = parser.parse_args(["x"])
    assert (ns.opt, ns.files, ns.force, ns.n, ns.mode) == (None, [], False, 5, "a")
    with pytest.raises(SystemExit):
        parser.parse_args(["x", "--mode", "c"])


def test_list_flags() -> None:
    def fn(*, bins: list[float] = [], procs: list[int] = [16, 1]) -> None: ...

    parser = _build_parser("prog", fn)
    ns = parser.parse_args(["--bins", "1.5,3.5", "--procs", "4"])
    assert ns.bins == [1.5, 3.5] and ns.procs == [4]
    ns = parser.parse_args(["--bins", ""])
    assert ns.bins == [] and ns.procs == [16, 1]


def test_list_must_be_keyword_only() -> None:
    def fn(bins: list[float] = []) -> None: ...

    with pytest.raises(TypeError, match="keyword-only"):
        _build_parser("prog", fn)


def test_bool_constraints() -> None:
    def positional(flag: bool) -> None: ...

    def defaulted_true(*, flag: bool = True) -> None: ...

    for fn in (positional, defaulted_true):
        with pytest.raises(TypeError, match="keyword-only with default False"):
            _build_parser("prog", fn)


def _run(disp: Dispatcher, *argv: str, monkeypatch) -> None:
    monkeypatch.setattr(sys, "argv", ["prog", *argv])
    disp.run()


def test_callable_dispatch(monkeypatch) -> None:
    calls = []

    def greet(name: str, *, loud: bool = False) -> None:
        calls.append((name, loud))

    disp = Dispatcher("prog", {"greet": greet})
    _run(disp, "greet", "ada", "--loud", monkeypatch=monkeypatch)
    assert calls == [("ada", True)]


def test_module_and_nested_dispatch(monkeypatch, capsys) -> None:
    leaf = types.ModuleType("fake_leaf")
    leaf.__doc__ = "Leaf docs."
    calls = []
    leaf.main = lambda: calls.append("ran")
    sys.modules["fake_leaf"] = leaf

    inner = types.ModuleType("fake_nested")
    inner.ping = lambda: calls.append("pong")
    inner._dispatcher = Dispatcher("prog nest", {"ping": inner.ping})
    sys.modules["fake_nested"] = inner

    disp = Dispatcher("prog", {"leaf": "fake_leaf", "nest": "fake_nested"})
    _run(disp, "leaf", monkeypatch=monkeypatch)
    _run(disp, "nest", "ping", monkeypatch=monkeypatch)
    assert calls == ["ran", "pong"]
    assert disp.tree() == Command(
        children={
            "leaf": Command(module="fake_leaf"),
            "nest": Command(children={"ping": Command()}, module="fake_nested"),
        }
    )

    _run(disp, "leaf", "-h", monkeypatch=monkeypatch)
    out = capsys.readouterr().out
    assert "Usage: prog leaf [args...]" in out and "Leaf docs." in out


def test_tree_carries_leaf_options_and_modules() -> None:
    def land(
        target: str,
        *,
        split: typing.Literal["loose", "normal"] = "normal",
        squash: bool = False,
        only: list[int] = [],
    ) -> None: ...

    disp = Dispatcher("prog", {"land": land, "gone": "protocli_no_such_module"})
    assert disp.tree().children == {
        "gone": Command(module="protocli_no_such_module"),
        "land": Command(
            flags={
                "-h": Flag(False),
                "--help": Flag(False),
                "--split": Flag(True, ("loose", "normal")),
                "--squash": Flag(False),
                "--only": Flag(True),
            }
        ),
    }


def test_unknown_command_exits(monkeypatch) -> None:
    disp = Dispatcher("prog", {})
    with pytest.raises(SystemExit):
        _run(disp, "ghost", monkeypatch=monkeypatch)


def test_unavailable_module_command(monkeypatch, capsys) -> None:
    # A listed command whose module cannot import (missing optional dep or a
    # module from an unmerged branch) fails cleanly, not with a traceback.
    disp = Dispatcher("prog", {"soon": "not_yet_merged_module"})
    with pytest.raises(SystemExit):
        _run(disp, "soon", monkeypatch=monkeypatch)
    assert "unavailable" in capsys.readouterr().err
    assert disp.get_completions(["soon"]) == []


def test_top_help_lists_commands(monkeypatch, capsys) -> None:
    def doer() -> None:
        """Does things."""

    disp = Dispatcher("prog", {"do": doer})
    _run(disp, monkeypatch=monkeypatch)
    out = capsys.readouterr().out
    assert "Usage: prog <command>" in out and "do  Does things." in out


def test_completions() -> None:
    def fn(*, mode: typing.Literal["x", "y"] = "x", n: int = 1) -> None: ...

    disp = Dispatcher("prog", {"cmd": fn})
    assert disp.get_completions([]) == ["cmd"]
    assert sorted(disp.get_completions(["cmd"])) == ["--mode", "--n"]
    assert disp.get_completions(["cmd", "--mode"]) == ["x", "y"]
    assert disp.get_completions(["ghost"]) == []
    assert Dispatcher("prog", {"cmd": lambda: None}).get_completions(["cmd"]) == []
    assert FILE_COMPLETION.startswith("\x1b")


def test_positional_completion() -> None:
    def fn(
        tool: typing.Annotated[str, Complete(lambda: ["ruff", "uv"])],
        tag: str,
        *,
        force: bool = False,
    ) -> None: ...

    disp = Dispatcher("prog", {"cmd": fn})
    assert disp.get_completions(["cmd"]) == ["ruff", "uv", "--force"]
    # the second positional carries no candidates, but flags stay legal
    assert disp.get_completions(["cmd", "ruff"]) == ["--force"]
    assert disp.get_completions(["cmd", "ruff", "1.2"]) == ["--force"]
    # a flag anywhere before the cursor does not consume a positional slot
    assert disp.get_completions(["cmd", "--force"]) == ["ruff", "uv"]


def test_literal_positional_completes() -> None:
    def fn(mode: typing.Literal["fast", "slow"]) -> None: ...

    assert Dispatcher("prog", {"cmd": fn}).get_completions(["cmd"]) == ["fast", "slow"]


def test_variadic_absorbs_the_tail_and_dedups() -> None:
    names = Complete(lambda: ["alpha", "beta"])

    def fn(*machines: typing.Annotated[str, names], quiet: bool = False) -> None: ...

    disp = Dispatcher("prog", {"cmd": fn})
    assert disp.get_completions(["cmd"]) == ["alpha", "beta", "--quiet"]
    assert disp.get_completions(["cmd", "alpha"]) == ["beta", "--quiet"]
    assert disp.get_completions(["cmd", "alpha", "beta"]) == ["--quiet"]

    def rep(*machines: typing.Annotated[str, Complete(names.values, repeat=True)]): ...

    disp = Dispatcher("prog", {"cmd": rep})
    assert disp.get_completions(["cmd", "alpha"]) == ["alpha", "beta"]


def test_variadic_dedup_counts_only_its_own_tokens() -> None:
    def fn(first: str, *rest: typing.Annotated[str, Complete(["a", "b"])]) -> None: ...

    disp = Dispatcher("prog", {"cmd": fn})
    assert disp.get_completions(["cmd", "a"]) == ["a", "b"]
    assert disp.get_completions(["cmd", "a", "a"]) == ["b"]


def test_flag_value_completion() -> None:
    def fn(
        *,
        voice: typing.Annotated[str, Complete(["ana", "bo"])] = "ana",
        speed: float = 1.0,
        loud: bool = False,
    ) -> None: ...

    disp = Dispatcher("prog", {"cmd": fn})
    assert disp.get_completions(["cmd", "--voice"]) == ["ana", "bo"]
    # a consumed flag value moves the cursor on; a store_true consumes nothing;
    # a given flag is not offered again
    assert disp.get_completions(["cmd", "--voice", "ana"]) == ["--speed", "--loud"]
    assert disp.get_completions(["cmd", "--loud"]) == ["--voice", "--speed"]
    assert disp.get_completions(["cmd", "--voice=ana"]) == ["--speed", "--loud"]
    # a value-less flag with no candidates offers nothing rather than flags
    assert disp.get_completions(["cmd", "--speed"]) == []


def test_file_completion_stays_the_sole_candidate() -> None:
    def fn(path: typing.Annotated[str, FILES], *, raw: bool = False) -> None: ...

    disp = Dispatcher("prog", {"cmd": fn})
    assert disp.get_completions(["cmd"]) == [FILE_COMPLETION]


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
def test_bash_completion_script(monkeypatch, capsys) -> None:
    _run(Dispatcher("prog", {}), "--bash-completion", monkeypatch=monkeypatch)
    script = capsys.readouterr().out
    # the fake tool lists two names plus the argv it received, or the files
    # sentinel when the word before the cursor is "f"
    setup = r"""alias pa='prog run fast'
prog() {
    if [[ ${*: -1} == f ]]; then printf '\033FILES\n'
    else printf '%s\n' alpha beta "$@"; fi
}
"""
    probe = r"""complete -p prog pa
COMP_WORDS=(prog al) COMP_CWORD=1
_proto_complete prog; echo "${COMPREPLY[*]}"
COMP_WORDS=(pa x '') COMP_CWORD=2
_proto_alias_complete pa; echo "${COMPREPLY[*]}"
COMP_WORDS=(prog f '') COMP_CWORD=2
_proto_complete prog 2>/dev/null; echo "${#COMPREPLY[@]}"
"""
    out = subprocess.run(
        ["bash", "-c", setup + script + probe], capture_output=True, text=True
    ).stdout.splitlines()
    assert out == [
        "complete -F _proto_complete prog",
        "complete -F _proto_alias_complete pa",
        "alpha",
        "alpha beta --complete run fast x",
        "0",
    ]


def test_completers_run_only_for_completion(monkeypatch) -> None:
    calls = []

    def machines() -> list[str]:
        calls.append(1)
        return ["alpha"]

    def fn(name: typing.Annotated[str, Complete(machines)]) -> None: ...

    disp = Dispatcher("prog", {"cmd": fn})
    _run(disp, "cmd", "alpha", monkeypatch=monkeypatch)
    _run(disp, "--help-all", monkeypatch=monkeypatch)
    assert calls == []
    assert disp.get_completions(["cmd"]) == ["alpha"]
    assert calls == [1]


def test_from_package(tmp_path, monkeypatch) -> None:
    pkg = tmp_path / "fakepkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    (pkg / "hello.py").write_text('"""Say hi."""\ndef main():\n    print("hi")\n')
    (pkg / "_private.py").write_text("def main():\n    pass\n")
    monkeypatch.syspath_prepend(str(tmp_path))

    disp = Dispatcher.from_package("fakepkg")
    assert disp.commands() == ["hello"]
    monkeypatch.setattr(sys, "argv", ["fakepkg", "hello"])
    disp.run()


def test_run_returns_the_leaf_exit_code() -> None:
    def fail(code: int) -> int:
        return code

    def check() -> bool:
        return True

    disp = Dispatcher("prog", {"fail": fail, "check": check, "noop": lambda: None})
    assert disp.run(["fail", "3"]) == 3
    assert disp.run(["check"]) == 0
    assert disp.run(["noop"]) == 0
    assert disp.run([]) == 0


def test_dispatcher_as_command_value(capsys) -> None:
    calls = []

    def export(*, out: str = "schemas") -> None:
        calls.append(out)

    group = Dispatcher("prog schema", {"export": export}, doc="Schema tools.")
    disp = Dispatcher("prog", {"schema": group})
    disp.run(["schema", "export", "--out", "x"])
    assert calls == ["x"]
    assert disp.tree() == Command(
        children={
            "schema": Command(
                children={
                    "export": Command(
                        flags={
                            "-h": Flag(False),
                            "--help": Flag(False),
                            "--out": Flag(True),
                        }
                    )
                }
            )
        }
    )
    assert disp.get_completions(["schema", "export"]) == ["--out"]

    disp.run([])
    assert "schema  Schema tools." in capsys.readouterr().out
    disp.run(["--help-all"])
    assert "usage: prog schema export" in capsys.readouterr().out


def test_param_help_from_docstring_args() -> None:
    def fn(source: str, *, version: str | None = None, force: bool = False) -> None:
        """Pull a dataset.

        Args:
            source: where to pull from
            version (str): published version,
                latest when omitted
            force: overwrite 100% of the cache

        Returns:
            nothing
        """

    text = _build_parser("prog", fn).format_help()
    assert "where to pull from" in text
    assert "published version, latest when omitted" in text
    assert "overwrite 100% of the cache" in text
    assert "nothing" not in text
