"""Connected services as Python objects in the agent's sandbox.

Each MCP server or built-in of a step becomes one object whose async methods are
its tools. This module chooses the names, writes the text the agent reads and
installs the objects. The tools' own functions, named ``<service>__<tool>``, stay
defined: the methods call them, so traces keep those names, and so does a prompt
that uses them.
"""

from __future__ import annotations

import builtins
import json
import keyword
import re
import sys
import textwrap
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from predict_rlm import ExecutionResult, RunContext
from predict_rlm import PredictRLM as _PredictRLM
from pydantic import JsonValue

from ...agent.contract import ToolSpec
from ...integrations.core import ConnectedService

# A service with more tools than this shows their names only, unless the step
# picked them with ``allow=[...]``.
NAMES_ONLY_ABOVE = 20

# Third-party modules agents often import, by the name they import them as. With
# Python's builtins and standard modules, a service may not take these names:
# ``import calendar`` would replace the service ``calendar``.
_COMMON_MODULES = frozenset(
    """
    PIL aiohttp bs4 dateutil docx dspy fitz httpx jinja2 lxml markdown matplotlib
    micropip networkx np numpy openpyxl pandas pd plt polars pyarrow pydantic
    pymupdf pyodide pypdf pytz reportlab requests scipy seaborn sklearn sqlalchemy
    sympy tabulate tqdm xlsxwriter yaml
    """.split()
)
_RESERVED = (
    _COMMON_MODULES
    | sys.stdlib_module_names
    | frozenset(dir(builtins))
    | frozenset(keyword.kwlist)
    | {"predict", "SUBMIT"}
)
_WIDTH = 70
_SOURCE = Path(__file__).with_name("_service_objects.py")

_TYPES: Mapping[str, str] = {
    "string": "str",
    "integer": "int",
    "number": "float",
    "boolean": "bool",
    "array": "list",
    "object": "dict",
    "null": "None",
}
# What the rest of an argument's text says, or, like ``title``, what adds nothing.
_WRITTEN = frozenset({"type", "description", "properties", "required", "items", "title"})

# What a schema may say beside a reference without adding a rule.
_NOTES = frozenset({"title", "description", "default", "examples"})
# The bounds JavaScript tools put on every whole number.
_LEAST_INTEGER, _MOST_INTEGER = -(2**53) + 1, 2**53 - 1

_Schema = dict[str, JsonValue]


@dataclass(frozen=True)
class _Tool:
    """One tool as the agent sees it, and the host function its method calls."""

    method: str
    function: str
    # The arguments that can be written in Python: name, type, required.
    parameters: tuple[tuple[str, str, bool], ...]
    catch_all: str | None
    # The description's first sentence.
    summary: str
    doc: str

    @property
    def signature(self) -> str:
        written = [
            f"{name}: {kind}" + ("" if required else " = None")
            for name, kind, required in self.parameters
        ]
        if self.catch_all is not None:
            written.append(f"**{self.catch_all}")
        return ", ".join(written)


@dataclass(frozen=True)
class _Service:
    """One service's object."""

    object: str
    service: ConnectedService
    # Sorted by method name.
    tools: tuple[_Tool, ...]
    # The search method: ``search_tools``, unless the service has such a tool.
    search: str

    @property
    def title(self) -> str:
        account = self.service.account
        named = "" if account is None else f', account "{account}"'
        count = len(self.tools)
        return f"{self.service.display_name}{named}, {count} tool{'' if count == 1 else 's'}"

    def section(self) -> str:
        """The service's own part of the agent's text."""
        count, name = len(self.tools), self.object
        if not self.service.narrowed and count > NAMES_ONLY_ABOVE:
            example = self.tools[1].method
            paragraphs = (
                f"All {count} tools, by name only. Before you call one, read its "
                f"description and arguments with help(), for example "
                f"help({name}.{example}).",
                f'To find tools by keyword, use {name}.{self.search}("keyword").',
            )
            listed = _wrapped(", ".join(tool.method for tool in self.tools))
            body = "\n".join(_wrapped(paragraph) for paragraph in paragraphs)
            return f"## {name}\n\n{body}\n\n{listed}"
        if self.service.narrowed:
            listed = "The 1 tool" if count == 1 else f"The {count} tools"
            heading = f"{listed} this step may use"
        else:
            heading = "Its only tool" if count == 1 else f"All {count} tools"
        arguments = "with its arguments" if count == 1 else "with their arguments"
        tools = "\n\n".join(
            f"await {name}.{tool.method}({tool.signature})\n" + textwrap.indent(tool.doc, "  ")
            for tool in self.tools
        )
        return f"## {name}\n\n{heading}, {arguments}:\n\n{tools}"


@dataclass(frozen=True)
class ServiceObjects:
    """The objects of one step's connected services, in the step's order."""

    services: tuple[_Service, ...]

    @classmethod
    def of(cls, tools: Sequence[ToolSpec], taken: Iterable[str]) -> ServiceObjects | None:
        """The objects of the services behind ``tools``; ``None`` without any.

        ``taken`` are the names the agent's code already uses: the step's inputs,
        outputs and tools. A service named like one of them, or like a builtin or
        a module agents import, is called ``<name>_service``.
        """
        grouped: dict[str, tuple[ConnectedService, list[ToolSpec]]] = {}
        for tool in tools:
            if tool.service is not None:
                grouped.setdefault(tool.service.name, (tool.service, []))[1].append(tool)
        if not grouped:
            return None
        used = {*taken, *(tool.name for tool in tools)}
        # A service keeps its own name before another one is renamed to it.
        plain = {
            name for name in grouped if name.isidentifier() and name not in used | _RESERVED
        }
        used |= plain
        services = []
        for name, (service, offered) in grouped.items():
            object_name = name if name in plain else _free(_identifier(f"{name}_service"), used)
            used.add(object_name)
            services.append(_service(object_name, service, offered))
        return cls(tuple(services))

    def text(self) -> str:
        """What the agent reads about its services, at the start and at every turn."""
        index = "\n".join(f"- {service.object}: {service.title}" for service in self.services)
        sections = "\n\n".join(service.section() for service in self.services)
        return (
            "# Connected services\n\n"
            "These Python objects are already defined. Do not import them.\n\n"
            f"{index}\n\n"
            "Each tool is an async method of its object. Call it with await.\n\n"
            f"{sections}"
        )

    def code(self) -> str:
        """The code that defines the objects in the sandbox."""
        described = [
            {
                "object": service.object,
                "title": service.title,
                "search": service.search,
                "tools": [
                    {
                        "method": tool.method,
                        "function": tool.function,
                        "parameters": tool.parameters,
                        "catch_all": tool.catch_all,
                        "doc": tool.doc,
                        "summary": tool.summary,
                    }
                    for tool in service.tools
                ],
            }
            for service in self.services
        ]
        source = (
            _SOURCE.read_text(encoding="utf-8")
            + f"\nimport json\ninstall(namespace, json.loads({json.dumps(described)!r}))\n"
        )
        return _apart(source)

    def check(self, marker: str) -> str:
        """Code that raises ``marker`` in a sandbox that does not have every object."""
        names = tuple(service.object for service in self.services)
        return _apart(
            f"if any(name not in namespace for name in {names!r}): raise NameError({marker!r})"
        )


def _apart(source: str) -> str:
    """Code that runs ``source`` apart from the agent's names, given as ``namespace``.

    A step input may be called ``any``, so neither side may see the
    other's names.
    """
    return (
        f"__import__('builtins').exec({source!r}, "
        "{'namespace': __import__('sys')._getframe().f_globals, "
        "'__name__': 'connected_services'})"
    )


class ServicePredictRLM(_PredictRLM):
    """PredictRLM for one run of a step with connected services.

    It overrides three private methods of PredictRLM: one writes the tools' text, one
    prepares a new sandbox session, and one is the only path of the agent's code into
    a sandbox, whatever its backend.
    """

    def __init__(self, signature: type, *, services: ServiceObjects, **options: object) -> None:
        self._services = services
        self._marker = f"connected services lost {uuid4().hex}"
        super().__init__(signature, **options)

    def _format_tool_docs(self, tools: dict[str, Callable[..., object]]) -> str:
        methods = {
            tool.function for service in self._services.services for tool in service.tools
        }
        others = {name: tool for name, tool in tools.items() if name not in methods}
        return f"{super()._format_tool_docs(others)}\n\n{self._services.text()}"

    async def _setup_runtime_modules(self, ctx: RunContext) -> None:
        await super()._setup_runtime_modules(ctx)
        # Always, as an interpreter the author passed in may hold an earlier run's objects.
        await self._define_services(ctx)

    async def _define_services(self, ctx: RunContext) -> None:
        # Sent as code: a file would need read access the author's sandbox may not give.
        await ctx.session.run_code(self._services.code())

    async def _run_session_code(
        self,
        ctx: RunContext,
        code: str,
        variables: Mapping[str, object] | None = None,
        *,
        timeout: float | None = None,
    ) -> ExecutionResult:
        """Run the agent's code, defining its services again first if a restart lost them.

        The check goes in the same request, as each one costs the default sandbox a few
        milliseconds per tool. Its marker is this run's own, so an error of the agent's
        code never looks like it, and that code never runs twice.
        """
        checked = f"{self._services.check(self._marker)}\n{code}"
        try:
            return await super()._run_session_code(ctx, checked, variables, timeout=timeout)
        except Exception as error:
            if self._marker not in str(error):
                raise
        await self._define_services(ctx)
        return await super()._run_session_code(ctx, checked, variables, timeout=timeout)


def _service(
    object_name: str, service: ConnectedService, offered: Sequence[ToolSpec]
) -> _Service:
    prefix = f"{service.name}__"
    wanted = {tool.name: _identifier(tool.name.removeprefix(prefix)) for tool in offered}
    # The methods whose name needs no change keep it.
    exact = {name for tool, name in wanted.items() if tool == prefix + name}
    used = set(exact)
    tools = []
    for tool in offered:
        method = wanted[tool.name]
        if tool.name != prefix + method:
            method = _free(method, used)
            used.add(method)
        tools.append((method, tool))
    search = "search_tools"
    if search in used:
        # The tool gives up the name, so the text about searching never changes.
        moved = _free(search, used)
        used.add(moved)
        tools = [(moved if method == search else method, tool) for method, tool in tools]
    return _Service(
        object=object_name,
        service=service,
        tools=tuple(
            _described(method, tool) for method, tool in sorted(tools, key=lambda item: item[0])
        ),
        search=search,
    )


def _identifier(name: str) -> str:
    """``name``, made only of letters, digits and "_", as a Python name."""
    if name.startswith("__"):
        name = f"tool{name}"
    elif not name or name[0].isdigit():
        name = f"_{name}"
    return f"{name}_" if keyword.iskeyword(name) else name


def _free(name: str, used: set[str]) -> str:
    while name in used:
        name += "_"
    return name


def _described(method: str, tool: ToolSpec) -> _Tool:
    description = (tool.description or "").strip() or "No description."
    schema = tool.input_schema or {}
    try:
        schema = _inlined(schema, schema, ())
        if not isinstance(schema, dict):
            raise _NotInlinedError
    except _NotInlinedError:
        # Such a schema cannot be written out, so it is shown as it is.
        arguments = [f"Arguments, by name (JSON Schema): {json.dumps(schema)}"]
        parameters: list[tuple[str, str, bool]] = []
        catch_all: str | None = "arguments"
    else:
        properties = _properties(schema)
        parameters = [
            (name, _type(properties[name]), required)
            for name, required in _names(schema)
            if _writable(name)
        ]
        arguments = _arguments(schema, top=True)
        by_name = [name for name in properties if not _writable(name)]
        catch_all = "arguments" if by_name else None
        while catch_all in properties:
            catch_all = f"{catch_all}_"
        if by_name:
            quoted = [json.dumps(name) for name in by_name]
            arguments.append(f"Pass {', '.join(quoted)} as **{{{quoted[0]}: value}}.")
        rules = _rules(schema, set())
        if rules:
            arguments.append(f"Rules across arguments (JSON Schema): {rules}")
    lines = [*description.splitlines(), *arguments]
    return _Tool(
        method=method,
        function=tool.name,
        parameters=tuple(parameters),
        catch_all=catch_all,
        summary=re.split(r"(?<=[.!?])\s", description.replace("\n", " "))[0],
        doc="\n".join(_wrapped(line) for line in lines),
    )


def _arguments(schema: _Schema, *, top: bool = False) -> list[str]:
    """One line per argument of an object, nested ones indented below theirs."""
    properties = _properties(schema)
    lines = []
    for name, required in _names(schema):
        described = properties[name]
        need = "required" if required else "optional"
        # The signature gives the types of a tool's own arguments, when it can name them.
        shown = need if top and _writable(name) else f"{_type(described)}, {need}"
        lines.append(f"{name} ({shown}){_about(described)}")
        lines += [f"  {line}" for line in _nested(described)]
    return lines


def _writable(name: str) -> bool:
    """Whether an argument can be written ``name=value`` in Python."""
    return name.isidentifier() and not keyword.iskeyword(name)


def _nested(schema: JsonValue) -> list[str]:
    if not isinstance(schema, dict):
        return []
    lines = _arguments(schema)
    items = schema.get("items")
    if isinstance(items, dict):
        about, inner = _about(items), _nested(items)
        if about or inner:
            lines += [f"each item{about or ':'}", *(f"  {line}" for line in inner)]
    return lines


def _about(schema: JsonValue) -> str:
    """What follows an argument's name: its description, values and other rules."""
    if schema is False:
        return ": Not allowed."
    if not isinstance(schema, dict):
        return ""
    parts = []
    description = schema.get("description")
    if isinstance(description, str) and description.strip():
        parts.append(" ".join(description.split()))
    values = schema.get("enum")
    if isinstance(values, list):
        parts.append(f"One of: {', '.join(json.dumps(value) for value in values)}.")
    limits, written = _limits(schema)
    parts += limits
    written |= {"enum"} | ({"anyOf"} if _union(schema) is not None else set())
    rules = _rules(schema, written)
    if rules:
        parts.append(f"Rules (JSON Schema): {rules}")
    return f": {' '.join(parts)}" if parts else ""


def _limits(schema: _Schema) -> tuple[list[str], set[str]]:
    """The common limits of an argument in words, and the schema keys they cover."""
    limits = []
    written = {"default", "minimum", "maximum", "minItems", "maxItems"}
    written |= {"minLength", "maxLength", "format", "uniqueItems"}
    if schema.get("default") is not None:
        limits.append(f"Default: {json.dumps(schema['default'])}.")
    for low, high, unit in (
        ("minimum", "maximum", ""),
        ("minItems", "maxItems", " items"),
        ("minLength", "maxLength", " characters"),
    ):
        least, most = schema.get(low), schema.get(high)
        if least == 0 and unit or (low == "minLength" and least == 1):
            # "Not empty" is on nearly every text argument and says nothing new.
            least = None
        if least == _LEAST_INTEGER:
            least = None
        if most == _MOST_INTEGER:
            most = None
        if least is not None and most is not None:
            limits.append(f"From {least} to {most}{unit}.")
        elif least is not None:
            limits.append(f"At least {least}{unit[:-1] if least == 1 else unit}.")
        elif most is not None:
            limits.append(f"At most {most}{unit[:-1] if most == 1 else unit}.")
    if schema.get("uniqueItems"):
        limits.append("No duplicates.")
    if isinstance(schema.get("format"), str):
        limits.append(f"Format: {schema['format']}.")
    return limits, written


def _rules(schema: _Schema, written: set[str]) -> str:
    """The rules no other text says, as JSON Schema; empty when there are none."""
    # "No other arguments" goes without saying below a list of arguments, unless a
    # pattern allows more. A refused call says so.
    listed = (
        schema.get("additionalProperties") is False
        and bool(_properties(schema))
        and "patternProperties" not in schema
    )
    left = {
        key: value
        for key, value in schema.items()
        if key not in _WRITTEN | written
        and not key.startswith("$")
        and key != "definitions"
        and not (key == "additionalProperties" and (value is True or listed))
        and not (key == "propertyNames" and value == {"type": "string"})
    }
    if isinstance(schema.get("items"), bool | list):
        left["items"] = schema["items"]
    return json.dumps(left) if left else ""


def _type(schema: JsonValue) -> str:
    if not isinstance(schema, dict):
        return "object"
    kind = schema.get("type")
    if isinstance(kind, list):
        return " | ".join(_TYPES[item] for item in kind if isinstance(item, str))
    if kind == "array":
        item = _type(schema.get("items"))
        return "list" if item == "object" else f"list[{item}]"
    if isinstance(kind, str):
        return _TYPES[kind]
    return _union(schema) or "object"


def _union(schema: _Schema) -> str | None:
    """The type of an ``anyOf`` that only lists types, such as text or null."""
    options = schema.get("anyOf")
    if not isinstance(options, list) or not all(
        isinstance(option, dict)
        and option.keys() == {"type"}
        and isinstance(option["type"], str)
        for option in options
    ):
        return None
    return " | ".join(_type(option) for option in options)


def _properties(schema: _Schema) -> _Schema:
    """An object's arguments, with those it only names as required."""
    properties, required = schema.get("properties"), schema.get("required")
    described = properties if isinstance(properties, dict) else {}
    named = [name for name in required if isinstance(name, str)] if required else []
    # The rule for arguments the schema does not describe, if it has one.
    other = schema.get("additionalProperties", True)
    return {**described, **{name: other for name in named if name not in described}}


def _names(schema: _Schema) -> list[tuple[str, bool]]:
    """An object's argument names with whether each is required, required ones first."""
    required = schema.get("required")
    needed = required if isinstance(required, list) else []
    names = [(name, name in needed) for name in _properties(schema)]
    return sorted(names, key=lambda item: not item[1])


class _NotInlinedError(Exception):
    """A schema whose references cannot be replaced without changing what it means."""


def _inlined(value: JsonValue, root: _Schema, within: tuple[str, ...]) -> JsonValue:
    """``value`` with every ``$ref`` replaced by what it refers to."""
    if isinstance(value, list):
        return [_inlined(item, root, within) for item in value]
    if not isinstance(value, dict):
        return value
    reference = value.get("$ref")
    if not isinstance(reference, str):
        return {
            key: _inlined(item, root, within)
            for key, item in value.items()
            if key not in ("definitions", "$defs") or value is not root
        }
    if reference in within or not reference.startswith("#/"):
        raise _NotInlinedError
    target: JsonValue = root
    for part in reference[2:].split("/"):
        part = part.replace("~1", "/").replace("~0", "~")
        if not isinstance(target, dict) or part not in target:
            raise _NotInlinedError
        target = target[part]
    found = _inlined(target, root, (*within, reference))
    beside = {
        key: _inlined(item, root, within)
        for key, item in value.items()
        if key not in ("$ref", "definitions", "$defs")
    }
    if not beside:
        return found
    # Rules beside a reference apply together with it, so one may not replace another.
    if not isinstance(found, dict) or any(
        key not in _NOTES and found.get(key) != rule for key, rule in beside.items()
    ):
        raise _NotInlinedError
    return {**found, **beside}


def _wrapped(text: str) -> str:
    indent = " " * (len(text) - len(text.lstrip()))
    return textwrap.fill(
        text,
        width=_WIDTH,
        subsequent_indent=indent,
        break_long_words=False,
        break_on_hyphens=False,
    )


__all__ = ["NAMES_ONLY_ABOVE", "ServiceObjects", "ServicePredictRLM"]
