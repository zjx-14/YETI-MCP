"""Read Click command definitions from runner source without importing them.

The benchmark runners import the pipeline package at module scope, so the
Click objects cannot be imported in this repository. The definitions are
recovered from the AST of ``@click.option`` and ``@cli.command`` decorators.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class ClickOption:
    names: list[str]
    default: Any = None
    default_set: bool = False
    required: bool = False
    multiple: bool = False
    is_flag: bool = False
    flag_pair: bool = False
    type_name: str | None = None
    choices: list[Any] | None = None
    case_sensitive: bool | None = None
    path_exists: bool | None = None

    @property
    def longs(self) -> list[str]:
        return [name for name in self.names if name.startswith("--")]

    @property
    def shorts(self) -> list[str]:
        return [name for name in self.names if name.startswith("-") and not name.startswith("--")]


@dataclass
class ClickCommand:
    name: str
    function: str
    options: list[ClickOption] = field(default_factory=list)
    positional: list[str] = field(default_factory=list)

    def long_names(self) -> set[str]:
        found: set[str] = set()
        for opt in self.options:
            found.update(opt.longs)
        return found


def _dotted(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value)
        return f"{base}.{node.attr}" if base else node.attr
    return ""


def _literal(node: ast.AST) -> Any:
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        value = _literal(node.operand)
        if isinstance(value, (int, float)):
            return -value
    if isinstance(node, (ast.List, ast.Tuple)):
        return [_literal(item) for item in node.elts]
    raise ValueError("not a literal")


def _type_info(
    node: ast.AST | None,
) -> tuple[str | None, list[Any] | None, bool | None, bool | None]:
    if node is None:
        return None, None, None, None
    if isinstance(node, ast.Name):
        return node.id, None, None, None
    if isinstance(node, ast.Attribute):
        return node.attr, None, None, None
    if isinstance(node, ast.Call):
        name = _dotted(node.func).split(".")[-1]
        if name == "Choice":
            choices = _literal(node.args[0]) if node.args else []
            case_sensitive = None
            for kw in node.keywords:
                if kw.arg == "case_sensitive":
                    case_sensitive = bool(_literal(kw.value))
            return "Choice", list(choices), None, case_sensitive
        if name == "Path":
            exists = None
            for kw in node.keywords:
                if kw.arg == "exists":
                    exists = bool(_literal(kw.value))
            return "Path", None, exists, None
        return name, None, None, None
    return None, None, None, None


def _option_names(call: ast.Call) -> list[str]:
    names: list[str] = []
    for arg in call.args:
        text = _literal(arg)
        if not isinstance(text, str) or not text.startswith("-"):
            continue
        if text.startswith("--") and "/--" in text:
            names.extend(part if part.startswith("--") else "--" + part for part in text.split("/"))
            continue
        names.append(text)
    return names


def _option_from_call(call: ast.Call) -> ClickOption:
    names = _option_names(call)
    raw_args = []
    for arg in call.args:
        try:
            raw_args.append(_literal(arg))
        except ValueError:
            raw_args.append(None)
    opt = ClickOption(
        names=names,
        flag_pair=any(isinstance(arg, str) and arg.startswith("--") and "/--" in arg for arg in raw_args),
    )
    type_node = None
    for kw in call.keywords:
        if kw.arg == "default":
            opt.default = _literal(kw.value)
            opt.default_set = True
        elif kw.arg == "required":
            opt.required = bool(_literal(kw.value))
        elif kw.arg == "multiple":
            opt.multiple = bool(_literal(kw.value))
        elif kw.arg == "is_flag":
            opt.is_flag = bool(_literal(kw.value))
        elif kw.arg == "type":
            type_node = kw.value
    type_name, choices, path_exists, case_sensitive = _type_info(type_node)
    opt.type_name = type_name
    opt.choices = choices
    opt.path_exists = path_exists
    opt.case_sensitive = case_sensitive
    if opt.flag_pair:
        opt.is_flag = True
    return opt


def _command_name(decorators: list[ast.AST], function_name: str) -> str | None:
    for dec in decorators:
        if not isinstance(dec, ast.Call):
            continue
        if not _dotted(dec.func).endswith(".command"):
            continue
        if dec.args:
            value = _literal(dec.args[0])
            if isinstance(value, str):
                return value
        if function_name.startswith("cmd_"):
            return function_name[4:].replace("_", "-")
        return function_name.replace("_", "-")
    return None


def parse_click_source(source: str) -> list[ClickCommand]:
    """Return Click subcommands in source order."""
    tree = ast.parse(source)
    commands: list[ClickCommand] = []
    for node in tree.body:
        if not isinstance(node, ast.FunctionDef):
            continue
        name = _command_name(node.decorator_list, node.name)
        if name is None:
            continue
        command = ClickCommand(name=name, function=node.name)
        for dec in node.decorator_list:
            if not isinstance(dec, ast.Call):
                continue
            label = _dotted(dec.func)
            if label.endswith(".option"):
                command.options.append(_option_from_call(dec))
            elif label.endswith(".argument"):
                if dec.args:
                    command.positional.append(str(_literal(dec.args[0])))
        commands.append(command)
    return commands


def parse_click_file(path: Path) -> list[ClickCommand]:
    return parse_click_source(path.read_text(encoding="utf-8"))


def slug_from_runner_name(filename: str) -> str:
    stem = filename
    if stem.endswith(".py"):
        stem = stem[:-3]
    if stem.startswith("run_"):
        stem = stem[4:]
    if stem.endswith("_benchmark"):
        stem = stem[: -len("_benchmark")]
    return stem.replace("-", "_")
