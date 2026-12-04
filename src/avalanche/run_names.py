"""Run names: a workflow's template for naming its runs, filled from each run's input.

Both the local operator and Delta check a template with :func:`run_name_fields`
when the workflow is defined and fill it with :func:`render_run_name` once, when a
run's input has been validated, then store the result with the run. A run whose
name cannot be filled has none, and every interface shows its run ID instead.
"""

from __future__ import annotations

import json
import unicodedata
from collections.abc import Mapping
from string import Formatter

from pydantic import BaseModel, JsonValue

# Longest name a run keeps, in characters; a longer one ends with an ellipsis.
MAX_RUN_NAME_LENGTH = 120
# Longest template a workflow may declare.
MAX_RUN_NAME_TEMPLATE_LENGTH = 1024
# Characters that reorder the text shown after them.
_BIDI_CONTROLS = frozenset("\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")


def _secret(rules: Mapping[str, JsonValue]) -> bool:
    return (
        rules.get("writeOnly") is True
        or rules.get("x-secret") is True
        or rules.get("format") == "password"
    )


def run_name_fields(
    template: str, input_schema: Mapping[str, JsonValue] | None
) -> tuple[str, ...]:
    """The input fields ``template`` names, in order; raise if it cannot be filled.

    ``input_schema`` is the run input's JSON schema, by field name. A field is a
    top-level input field written ``{name}``; ``{{`` and ``}}`` stand for braces.
    Attribute access, indexing, conversions and format specs are refused so that
    every host fills a template the same way, and so is a secret field (``writeOnly``,
    ``x-secret`` or ``format: password``), which a run name would show to everyone.
    """
    if not isinstance(template, str):
        raise TypeError("run_name must be a string")
    if not template.strip():
        raise ValueError("run_name must not be empty")
    if len(template) > MAX_RUN_NAME_TEMPLATE_LENGTH:
        raise ValueError(f"run_name exceeds {MAX_RUN_NAME_TEMPLATE_LENGTH} characters")
    fields: list[str] = []
    try:
        parsed = list(Formatter().parse(template))
    except ValueError as exc:
        raise ValueError(f"run_name {template!r}: {exc}") from exc
    for _, field, format_spec, conversion in parsed:
        if field is None:
            continue
        if not field.isidentifier():
            raise ValueError(
                f"run_name {template!r}: write each field as {{name}}, a top-level "
                f"input field (got {{{field}}})"
            )
        if format_spec or conversion:
            raise ValueError(
                f"run_name {template!r}: field {{{field}}} takes no conversion or format spec"
            )
        if input_schema is None:
            raise ValueError(f"run_name {template!r} names {{{field}}}, but declares no input=")
        properties = input_schema.get("properties")
        rules = properties.get(field) if isinstance(properties, Mapping) else None
        if not isinstance(rules, Mapping):
            raise ValueError(f"run_name {template!r}: the input declares no field {field!r}")
        choices = rules.get("anyOf")
        if _secret(rules) or (
            isinstance(choices, list)
            and any(isinstance(choice, Mapping) and _secret(choice) for choice in choices)
        ):
            raise ValueError(f"run_name {template!r}: field {field!r} is secret")
        fields.append(field)
    return tuple(fields)


def name_run(template: str, validated_input: BaseModel | None) -> str | None:
    """Fill ``template`` from a validated run input, as :func:`render_run_name` does.

    A workflow without input can still declare a template without fields.
    """
    if validated_input is None:
        return render_run_name(template, {})
    fields = {field for _, field, _, _ in Formatter().parse(template) if field is not None}
    return render_run_name(
        template, validated_input.model_dump(mode="json", by_alias=False, include=fields)
    )


def name_run_from_json(
    template: str,
    values: Mapping[str, JsonValue] | None,
    input_schema: Mapping[str, JsonValue] | None,
) -> str | None:
    """Fill ``template`` from a run input in JSON form, as :func:`name_run` does.

    For a host that validates input against the JSON schema without building the
    model (Delta): a field the input leaves out takes its schema ``default``, as the
    validated model would.
    """
    properties = (input_schema or {}).get("properties")
    filled = dict(values or {})
    for _, field, _, _ in Formatter().parse(template):
        if field is None or field in filled or not isinstance(properties, Mapping):
            continue
        rules = properties.get(field)
        if isinstance(rules, Mapping) and "default" in rules:
            filled[field] = rules["default"]
    return render_run_name(template, filled)


def _text(value: JsonValue) -> str | None:
    if isinstance(value, str):
        return value
    if isinstance(value, bool | int | float):
        return json.dumps(value)
    return None  # null, a list or an object names nothing


def render_run_name(template: str, values: Mapping[str, JsonValue]) -> str | None:
    """Fill a checked ``template`` with a run's validated input values, in JSON form.

    Returns None when a field is missing, null, a list or an object, or when the
    result is blank: the run then has no name. Whitespace, control characters and
    bidirectional overrides (line breaks and terminal escapes among them) become one
    space between words, and a name longer than ``MAX_RUN_NAME_LENGTH`` is cut and
    ends with an ellipsis.
    """
    parts: list[str] = []
    for literal, field, _, _ in Formatter().parse(template):
        parts.append(literal)
        if field is None:
            continue
        text = _text(values.get(field))
        if text is None:
            return None
        parts.append(text)
    text = "".join(
        " " if unicodedata.category(char) == "Cc" or char in _BIDI_CONTROLS else char
        for char in "".join(parts)
    )
    name = " ".join(text.split())
    if not name:
        return None
    if len(name) > MAX_RUN_NAME_LENGTH:
        name = name[: MAX_RUN_NAME_LENGTH - 1].rstrip() + "…"
    return name
