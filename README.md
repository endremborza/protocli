# protocli

[![pypi](https://img.shields.io/pypi/v/protocli.svg)](https://pypi.org/project/protocli/)

Signature-driven CLI dispatcher: typed function signatures become argparse parsers, modules become lazily-imported subcommands, with nested dispatch, `--help-all` and lazy shell completions.

```python
# mytool/__main__.py
from protocli import Dispatcher

Dispatcher(
    "mytool",
    {
        "greet": greet,          # a callable: its signature IS the parser
        "db": "mytool.db",       # a module path: lazy-imported on dispatch
        "cache": Dispatcher(     # a nested group, listed with its doc
            "mytool cache", {"clear": clear}, doc="Cache tools."
        ),
    },
).run()
```

`run(argv=None)` dispatches `argv` (default `sys.argv[1:]`) and returns the leaf's `int` result as the exit code, `0` for anything else, so `main = Dispatcher(...).run` serves as a console-script entry point and `main(["greet", "ada"])` drives it from tests.

A callable (or a module's `main`) maps to CLI arguments by signature:

```python
def greet(
    name: str,                        # required positional
    title: str | None = None,         # optional positional
    *rest: str,                       # variadic
    loud: bool = False,               # --loud   (keyword-only, default False)
    times: int = 1,                   # --times N
    lang: Literal["en", "hu"] = "en", # --lang restricted to choices
    tags: list[str] = [],             # --tags a,b,c  (comma-separated)
): ...
```

Each parameter's `--help` text comes from the function's Google-style `Args:` section; continuation lines are joined:

```python
def pull(source: str, *, dest: str | None = None):
    """Download a published dataset.

    Args:
        source: project URL or path
        dest: target directory, the pull cache when omitted
    """
```

## Dynamic completions

`Literal` fixes a closed set the parser enforces. `Complete` carries candidates the parser never sees — computed on demand, when the shell asks and only then:

```python
from typing import Annotated
from protocli import Complete, FILES

Machine = Annotated[str, Complete(inventory.get_names)]   # any () -> Sequence[str]

def deploy(*names: Machine, config: Annotated[str, FILES] = ""): ...
```

`deploy <TAB>` offers the machine names, dropping the ones already typed (`Complete(fn, repeat=True)` keeps them); `--config <TAB>` defers to the shell's native pathname completion.

The completer runs on the `--complete` path alone — never on dispatch, never under `--help-all`. Its values are advisory and never become argparse `choices`, so an unknown value reaches the function and is rejected there, with the function's own error. That is the difference from `Literal`, and the reason the two are exclusive on one parameter.

Completion resolves which parameter the cursor sits on, so positionals, variadics and flag values all complete, and a flag already given is not offered again. A module can instead expose a `get_completions(rest)` hook when candidates depend on more than one argument, or its own nested `_dispatcher = Dispatcher(...)`.

`mytool --help-all` prints every parser in the tree.

`Dispatcher.tree()` returns the whole CLI as data, for tools that check command lines written elsewhere (docs, scripts) against it: a `Command` per node, with `children` for a group, `flags` for a leaf protocli parses (a `Flag` per option: whether it takes a value, and its `Literal` choices), neither for a leaf that reads `sys.argv` itself or a module that will not import, and the `module` the command loads from.

Auto-discovery over a package's public modules:

```python
Dispatcher.from_package("mytool").run()
```

## Bash completion

`mytool --bash-completion` prints the bash script that completes `mytool` and every alias onto it; on each TAB it asks `mytool --complete <words before the cursor>` for candidates. Load it from `~/.bashrc`, after the aliases:

```bash
eval "$(mytool --bash-completion)"
```

To start the tool only on its first TAB, put this line in a file named after the tool in `~/.local/share/bash-completion/completions/`. The line is the same for every tool, and an alias onto the tool completes once the tool's script has loaded:

```bash
eval "$("${BASH_SOURCE##*/}" --bash-completion 2>/dev/null)"
```
