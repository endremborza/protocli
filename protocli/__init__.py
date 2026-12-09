"""Signature-driven CLI dispatcher.

Command values are module paths (``str``) for lazy import, callables for direct
invocation, or ``Dispatcher`` instances for an inline nested group. Module-backed
commands support nested dispatch (set a module-level ``_dispatcher``) or
signature-driven argument parsing. ``run`` returns the leaf's ``int`` result as
the exit code (``0`` for anything else), so ``main = Dispatcher(...).run`` works
as a console-script entry point.

Argument handling: if the leaf's ``main`` (or a callable target) takes no
parameters, the dispatcher intercepts ``-h``/``--help`` and prints
``Usage: <prog> [args...]`` + the docstring. If it takes parameters, the
dispatcher introspects the signature and builds an ``argparse`` parser from
it. Signature → CLI shape:

- ``name: str``                → required positional
- ``name: str | None = None``  → optional positional (``nargs="?"``)
- ``*files: str``              → variadic positional (``nargs="*"``)
- ``*, force: bool = False``   → ``--force`` (``store_true``); bools must be
                                  keyword-only with default ``False`` (name with
                                  negation built in if needed, e.g. ``no_color``)
- ``*, n: int = 5``            → ``--n N`` with default
- ``*, m: Literal["a","b"]``   → ``--m`` restricted to choices
- ``*, xs: list[float] = []``  → ``--xs 1.5,3.5`` (comma-separated; ``""`` → [];
                                  keyword-only, like bools)
- ``Annotated[str, Complete(f)]`` → shell candidates from ``f()``, computed
                                  only when completion is requested

Argparse owns ``--help`` and error messages for signature-dispatched leaves. A
parameter's help text comes from the function's Google-style ``Args:`` section.

Completion resolves which parameter the cursor sits on — positionals included,
variadics absorbing the tail — and offers that parameter's ``Literal`` choices
or its ``Complete`` values. A ``Complete`` is advisory and never becomes
argparse ``choices``: an unknown value reaches the function and is rejected
there, with the function's own error rather than argparse's.

``--bash-completion`` prints the bash script that completes the tool and every
alias onto it, by calling ``--complete`` on each TAB.
"""

import argparse
import importlib
import inspect
import pkgutil
import re
import shlex
import sys
import types
import typing
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

__version__ = "1.0.0"

_SKIP = frozenset({"__main__", "__init__", "constants", "cli"})
DISP_VAR = "_dispatcher"
COMP_FUN = "get_completions"
_HELP_FLAGS = (["-h"], ["--help"])
_ARGS_HEADERS = frozenset({"Args:", "Arguments:"})
_PARAM_LINE = re.compile(r"\*{0,2}(\w+)(?:\s*\([^)]*\))?:\s*(.*)")

# Sentinel requesting the shell's native pathname completion — it handles ``~``,
# ``/``, ``$VAR`` and absolute/relative paths, which a static candidate list
# cannot. Reached as ``Annotated[str, FILES]`` or returned by a leaf's
# ``get_completions``, and valid only as the sole candidate. The
# ``--bash-completion`` script recognises it.
FILE_COMPLETION = "\x1bFILES"
_BASH_SCRIPT = Path(__file__).with_name("complete.bash")


@dataclass(frozen=True)
class Complete:
    """Completion candidates for one parameter, carried in ``Annotated``.

    ``values`` is a sequence, or a zero-argument callable returning one. The
    callable runs on the ``--complete`` path alone — never on dispatch, and
    never under ``--help-all``, which walks every leaf in the tree.

    Candidates never reach argparse as ``choices``; validating the value is
    the target function's job. That is the whole difference from ``Literal``,
    which fixes a closed set the parser can enforce, and the reason the two
    are exclusive.

    ``repeat`` re-offers values already given to a variadic positional.
    """

    values: Callable[[], Sequence[str]] | Sequence[str]
    repeat: bool = False

    def resolve(self) -> list[str]:
        return list(self.values() if callable(self.values) else self.values)


FILES = Complete((FILE_COMPLETION,))


@dataclass(frozen=True)
class Flag:
    """A leaf's option: whether it takes a value, and the values it is limited to."""

    takes_value: bool
    choices: tuple[str, ...] | None = None


@dataclass(frozen=True)
class Command:
    """A node of ``Dispatcher.tree()``.

    A group has ``children``. A leaf protocli parses has ``flags``: every option
    its parser takes, ``-h``/``--help`` included. A leaf that reads ``sys.argv``
    itself, or a command whose module will not import, has neither, so any words
    may follow it. ``module`` is the module the command loads from, ``None`` for
    a callable or an inline ``Dispatcher``.
    """

    children: "dict[str, Command] | None" = None
    flags: dict[str, Flag] | None = None
    module: str | None = None


def _unwrap_annotation(ann: object) -> tuple[object, list | None, Complete | None]:
    """Return ``(base_type, choices_or_None, completer_or_None)``.

    Peels ``Annotated[...]`` (picking up a ``Complete``), ``Literal[...]``
    (returns element type + values as choices) and ``Optional[T]``/``T | None``
    (returns ``T``).
    """
    origin = typing.get_origin(ann)
    args = typing.get_args(ann)
    if origin is typing.Annotated:
        base, choices, completer = _unwrap_annotation(args[0])
        for meta in args[1:]:
            if isinstance(meta, Complete):
                completer = meta
        if choices is not None and completer is not None:
            raise TypeError(
                f"{ann}: Literal and Complete are exclusive — a Literal already"
                " completes to its own choices"
            )
        return base, choices, completer
    if origin is typing.Literal:
        return type(args[0]), list(args), None
    if origin is typing.Union or origin is types.UnionType:
        non_none = [a for a in args if a is not type(None)]
        if len(non_none) == 1:
            return _unwrap_annotation(non_none[0])
    return ann, None, None


def _csv_of(elem: type) -> Callable[[str], list]:
    """Parser for a comma-separated ``list[elem]`` flag value; ``""`` → []."""

    def parse(s: str) -> list:
        return [elem(e) for e in s.split(",") if e]

    return parse


def _depth(line: str) -> int:
    return len(line) - len(line.lstrip())


def _param_docs(doc: str | None) -> dict[str, str]:
    """``{param: description}`` from a Google-style ``Args:`` docstring section.

    An entry is ``name: text`` or ``name (type): text``; deeper-indented lines
    continue it; a blank or dedented line ends the section.
    """
    lines = inspect.cleandoc(doc or "").splitlines()
    header = next(
        (i for i, ln in enumerate(lines) if ln.strip() in _ARGS_HEADERS), None
    )
    if header is None:
        return {}
    base = _depth(lines[header])
    out: dict[str, str] = {}
    entry_depth = name = None
    for line in lines[header + 1 :]:
        depth = _depth(line)
        if not line.strip() or depth <= base:
            break
        entry_depth = entry_depth or depth
        match = _PARAM_LINE.fullmatch(line.strip()) if depth == entry_depth else None
        if match:
            name = match[1]
            out[name] = match[2]
        elif name is not None:
            out[name] += " " + line.strip()
    return out


def _build_parser(prog: str, fn: Callable) -> argparse.ArgumentParser:
    """Generate an argparse parser from ``fn``'s signature."""
    sig = inspect.signature(fn)
    hints = typing.get_type_hints(fn, include_extras=True)
    doc = (fn.__doc__ or "").strip().split("\n", 1)[0]
    helps = _param_docs(fn.__doc__)
    parser = argparse.ArgumentParser(prog=prog, description=doc)
    for name, param in sig.parameters.items():
        raw_ann = hints.get(name, str)
        ann, choices, _ = _unwrap_annotation(raw_ann)
        kwargs: dict = {}
        if name in helps:
            kwargs["help"] = helps[name].replace("%", "%%")
        if choices is not None:
            kwargs["choices"] = choices
        kind = param.kind
        if kind is inspect.Parameter.VAR_POSITIONAL:
            kwargs["type"] = ann
            kwargs["nargs"] = "*"
            parser.add_argument(name, **kwargs)
            continue
        if ann is bool:
            if kind is not inspect.Parameter.KEYWORD_ONLY or param.default is not False:
                raise TypeError(
                    f"bool param {name!r} must be keyword-only with default False"
                )
            kwargs["action"] = "store_true"
            parser.add_argument(f"--{name.replace('_', '-')}", **kwargs)
            continue
        if typing.get_origin(ann) is list:
            if kind is not inspect.Parameter.KEYWORD_ONLY:
                raise TypeError(f"list param {name!r} must be keyword-only")
            elem = (typing.get_args(ann) or (str,))[0]
            kwargs["type"] = _csv_of(elem)
            kwargs["default"] = param.default
            parser.add_argument(f"--{name.replace('_', '-')}", **kwargs)
            continue
        kwargs["type"] = ann
        if kind is inspect.Parameter.KEYWORD_ONLY:
            kwargs["default"] = param.default
            parser.add_argument(f"--{name.replace('_', '-')}", **kwargs)
        elif param.default is not inspect.Parameter.empty:
            kwargs["default"] = param.default
            kwargs["nargs"] = "?"
            parser.add_argument(name, **kwargs)
        else:
            parser.add_argument(name, **kwargs)
    return parser


def _sig_help(prog: str, fn: Callable) -> list[str] | None:
    """Return ``[parser.format_help().rstrip()]`` if ``fn`` has parameters."""
    if not inspect.signature(fn).parameters:
        return None
    return [_build_parser(prog, fn).format_help().rstrip()]


def _flags_of(
    sig: inspect.Signature, hints: dict
) -> dict[str, tuple[inspect.Parameter, bool]]:
    """``--flag`` → (param, whether it takes a value). Bools are ``store_true``."""
    out = {}
    for name, param in sig.parameters.items():
        if param.kind is not inspect.Parameter.KEYWORD_ONLY:
            continue
        base, _, _ = _unwrap_annotation(hints.get(name, str))
        out[f"--{name.replace('_', '-')}"] = (param, base is not bool)
    return out


def _leaf_flags(fn: Callable) -> dict[str, Flag] | None:
    """The options ``_build_parser`` gives ``fn``; ``None`` if it reads argv itself."""
    sig = inspect.signature(fn)
    if not sig.parameters:
        return None
    hints = typing.get_type_hints(fn, include_extras=True)
    flags = {opt: Flag(False) for [opt] in _HELP_FLAGS}
    for opt, (param, takes_value) in _flags_of(sig, hints).items():
        _, choices, _ = _unwrap_annotation(hints.get(param.name, str))
        flags[opt] = Flag(takes_value, tuple(map(str, choices)) if choices else None)
    return flags


def _cursor_param(
    sig: inspect.Signature, flags: dict, rest: list[str]
) -> tuple[inspect.Parameter | None, list[str], bool]:
    """Resolve which parameter the shell is completing.

    ``rest`` holds the tokens before the cursor (the partial word is the
    shell's to filter). Returns the parameter, the positional tokens already
    bound to it, and whether the cursor sits on a flag's value. The parameter
    is ``None`` once every positional is filled and only flags remain.
    """
    bound: list[str] = []
    i = 0
    while i < len(rest):
        tok = rest[i]
        entry = flags.get(tok.split("=", 1)[0])
        if entry is None:
            bound.append(tok)
            i += 1
            continue
        param, takes_value = entry
        if takes_value and "=" not in tok:
            if i + 1 == len(rest):
                return param, bound, True
            i += 2
            continue
        i += 1
    for param in sig.parameters.values():
        if param.kind is inspect.Parameter.KEYWORD_ONLY:
            continue
        if param.kind is inspect.Parameter.VAR_POSITIONAL:
            return param, bound, False
        if not bound:
            return param, bound, False
        bound = bound[1:]
    return None, bound, False


def _sig_completions(fn: Callable, rest: list[str]) -> list[str]:
    """Derive shell-completion candidates from ``fn``'s signature.

    The parameter under the cursor contributes its ``Literal`` choices or its
    ``Complete`` values; flags are legal wherever a positional is, so they are
    appended — but not on a flag's own value, where nothing else is. A flag
    already given is not offered again: none repeats, the last one wins.
    """
    sig = inspect.signature(fn)
    if not sig.parameters:
        return []
    hints = typing.get_type_hints(fn, include_extras=True)
    flags = _flags_of(sig, hints)
    param, bound, on_value = _cursor_param(sig, flags, rest)
    typed = {tok.split("=", 1)[0] for tok in rest}
    unused = [f for f in flags if f not in typed]
    if param is None:
        return unused
    _, choices, completer = _unwrap_annotation(hints.get(param.name, str))
    values = completer.resolve() if completer is not None else list(choices or [])
    if FILE_COMPLETION in values:
        return [FILE_COMPLETION]
    repeat = completer.repeat if completer is not None else False
    if param.kind is inspect.Parameter.VAR_POSITIONAL and not repeat:
        given = set(bound)
        values = [v for v in values if v not in given]
    return values if on_value else values + unused


def _bash_completion(prog: str) -> str:
    files = "$'" + FILE_COMPLETION.encode("unicode_escape").decode() + "'"
    script = _BASH_SCRIPT.read_text()
    return script.replace("__PROTO_FILES__", files).replace(
        "__PROTO_PROG__", shlex.quote(prog)
    )


def _exit_code(result: object) -> int:
    return result if isinstance(result, int) and not isinstance(result, bool) else 0


@dataclass(frozen=True)
class _Leaf:
    fn: Callable
    complete: Callable[[list[str]], list[str]] | None = None


class Dispatcher:
    """Unified CLI dispatcher.

    Construct directly with an explicit command dict, or via ``from_package``
    for auto-discovery. Dict values that are ``str`` are treated as module
    paths (lazy-imported on dispatch); callables are invoked directly; a
    ``Dispatcher`` is a nested group, listed with its ``doc``. Leaf
    ``main()`` / callable targets either take no params (dispatcher handles
    ``--help`` via docstring) or accept signature-driven args (argparse owns
    ``--help`` and parsing).
    """

    def __init__(
        self,
        prog: str,
        commands: dict[str, "str | Callable | Dispatcher"],
        doc: str = "",
    ):
        self._prog = prog
        self._commands = commands
        self.doc = doc

    @classmethod
    def from_package(cls, package: str, prog: str | None = None) -> "Dispatcher":
        mod = importlib.import_module(package)
        commands: dict[str, str | Callable | Dispatcher] = {
            m.name: f"{package}.{m.name}"
            for m in pkgutil.iter_modules(mod.__path__)
            if m.name not in _SKIP and not m.name.startswith("_")
        }
        return cls(prog=prog or package.rsplit(".", 1)[-1], commands=commands)

    def commands(self) -> list[str]:
        return sorted(self._commands)

    def tree(self) -> Command:
        """The whole CLI as data: every group, leaf and option, each module imported."""
        return Command(children={cmd: self._subtree(cmd) for cmd in self.commands()})

    def _subtree(self, cmd: str) -> Command:
        target = self._commands[cmd]
        module = target if isinstance(target, str) else None
        try:
            node, _ = self._resolve(cmd)
        except ImportError:
            return Command(module=module)
        if isinstance(node, Dispatcher):
            return Command(children=node.tree().children, module=module)
        return Command(flags=_leaf_flags(node.fn), module=module)

    def _resolve(self, cmd: str) -> "tuple[Dispatcher | _Leaf, str | None]":
        """The command's node and doc; ``ImportError`` if its module won't import."""
        target = self._commands[cmd]
        if isinstance(target, Dispatcher):
            return target, target.doc
        if callable(target):
            return _Leaf(target), target.__doc__
        mod = importlib.import_module(target)
        child = getattr(mod, DISP_VAR, None)
        if child is not None:
            return child, mod.__doc__
        return _Leaf(mod.main, getattr(mod, COMP_FUN, None)), mod.__doc__

    def _get_doc(self, cmd: str) -> str:
        try:
            _, doc = self._resolve(cmd)
        except ImportError:
            return ""
        return (doc or "").strip().split("\n")[0]

    def _help_lines(self) -> list[str]:
        cmds = self.commands()
        lines = [f"Usage: {self._prog} <command> [args...]"]
        if cmds:
            width = max(len(c) for c in cmds)
            lines.append("Commands:")
            for cmd in cmds:
                doc = self._get_doc(cmd)
                suffix = f"  {doc}" if doc else ""
                lines.append(f"  {cmd:<{width}}{suffix}")
        return lines

    def _collect_help_all(self, sections: list[list[str]]) -> None:
        sections.append(self._help_lines())
        for cmd in self.commands():
            prog = f"{self._prog} {cmd}"
            try:
                node, _ = self._resolve(cmd)
            except ImportError:
                continue
            if isinstance(node, Dispatcher):
                node._collect_help_all(sections)
                continue
            sig = _sig_help(prog, node.fn)
            if sig:
                sections.append(sig)
            elif node.complete is not None:
                subs = node.complete([])
                if subs:
                    sections.append([prog, f"  {', '.join(subs)}"])

    @staticmethod
    def _print_leaf_help(prog: str, doc: str | None) -> None:
        print(f"Usage: {prog} [args...]")
        text = (doc or "").strip()
        if text:
            print(text)

    def _invoke(self, prog: str, fn: Callable, rest: list[str], doc: str | None) -> int:
        sys.argv = [prog, *rest]
        if not inspect.signature(fn).parameters:
            if rest[:1] in _HELP_FLAGS:
                self._print_leaf_help(prog, doc)
                return 0
            return _exit_code(fn())
        parser = _build_parser(prog, fn)
        parsed = parser.parse_args(rest)
        call_args, call_kwargs = [], {}
        for pname, param in inspect.signature(fn).parameters.items():
            val = getattr(parsed, pname)
            if param.kind is inspect.Parameter.VAR_POSITIONAL:
                call_args.extend(val)
            elif param.kind is inspect.Parameter.KEYWORD_ONLY:
                call_kwargs[pname] = val
            else:
                call_args.append(val)
        return _exit_code(fn(*call_args, **call_kwargs))

    def run(self, argv: Sequence[str] | None = None) -> int:
        """Dispatch ``argv`` (default ``sys.argv[1:]``); return the exit code."""
        argv = list(sys.argv[1:] if argv is None else argv)

        if not argv or argv[:1] in _HELP_FLAGS:
            print("\n".join(self._help_lines()))
            return 0

        if argv[0] == "--help-all":
            sections: list[list[str]] = []
            self._collect_help_all(sections)
            print("\n\n".join("\n".join(s) for s in sections))
            return 0

        if argv[0] == "--complete":
            for line in self.get_completions(argv[1:]):
                print(line)
            return 0

        if argv[0] == "--bash-completion":
            print(_bash_completion(self._prog), end="")
            return 0

        cmd, *rest = argv
        if cmd not in self._commands:
            print(f"Unknown command: {cmd}", file=sys.stderr)
            raise SystemExit(1)
        try:
            node, doc = self._resolve(cmd)
        except ImportError as e:
            print(f"command {cmd!r} is unavailable: {e}", file=sys.stderr)
            raise SystemExit(1)
        if isinstance(node, Dispatcher):
            return node.run(rest)
        return self._invoke(f"{self._prog} {cmd}", node.fn, rest, doc)

    def get_completions(self, args: list[str]) -> list[str]:
        if not args:
            return self.commands()
        cmd, *rest = args
        if cmd not in self._commands:
            return []
        try:
            node, _ = self._resolve(cmd)
        except ImportError:
            return []
        if isinstance(node, Dispatcher):
            return node.get_completions(rest)
        if node.complete is not None:
            return node.complete(rest)
        return _sig_completions(node.fn, rest)
