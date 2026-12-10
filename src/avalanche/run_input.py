"""Check and build a run's input, the same way on every host.

A start is checked against the input JSON schema recorded for the workflow, so a
caller learns at once which field fails and why, before any run exists. The run
then builds its input from the model itself: a model validator, or a rule the
schema cannot express, fails the run there. Such a run cannot succeed on a retry:
every host fails it once, with the model's own messages.
"""

from __future__ import annotations

import functools
import json
import re
from collections.abc import Iterator, Mapping
from typing import Any

from pydantic import ValidationError

from .policies import NonRetryableError

INPUT_INVALID = "input_invalid"
_MAX_REPORTED_ERRORS = 10
# Pydantic prefixes a validator's own message with its error kind.
_KIND_PREFIXES = ("Value error, ", "Assertion failed, ")


class RunInputInvalidError(NonRetryableError):
    """The run's input does not satisfy its workflow's input model."""

    code = INPUT_INVALID


def _describe(error: Any, within: tuple[str, ...]) -> str:
    message = str(error["msg"])
    for prefix in _KIND_PREFIXES:
        message = message.removeprefix(prefix)
    location = ".".join(str(part) for part in (*within, *error["loc"]))
    return f"{location}: {message}" if location else message


def describe_validation_errors(exc: ValidationError, within: tuple[str, ...] = ()) -> str:
    """The model's messages and field locations; never the values themselves.

    ``within`` is the location of the validated value, for a value checked alone.
    """
    errors = exc.errors(include_url=False, include_input=False, include_context=False)
    parts = [_describe(error, within) for error in errors[:_MAX_REPORTED_ERRORS]]
    if len(errors) > _MAX_REPORTED_ERRORS:
        parts.append(f"and {len(errors) - _MAX_REPORTED_ERRORS} more")
    return "; ".join(parts)


def input_invalid_message(input_type: type, exc: ValidationError) -> str:
    """The model's messages and field locations; never the input values themselves."""
    errors = describe_validation_errors(exc)
    return f"The run's input is invalid: {errors} ({input_type.__name__})"


def build_run_input(input_type: type | None, raw_input: Any) -> Any:
    """The run input value, or RunInputInvalidError when the model refuses it."""
    from .dag import _build_input_value

    if input_type is None:
        return _build_input_value(None, raw_input)
    try:
        return _build_input_value(input_type, raw_input)
    except ValidationError as exc:
        raise RunInputInvalidError(input_invalid_message(input_type, exc)) from exc


# Keywords a recorded input schema carries for check_run_input; JSON Schema ignores them.
# The version says the schema was made by run_input_schema; without it nothing is checked.
_CHECK_VERSION_KEY = "x-avalanche-input-check"
_CHECK_VERSION = 1
# On a model's object: each property and every name the model accepts for it.
_NAMES_KEY = "x-avalanche-names"
# On a schema whose value only the model can judge (a before, wrap or plain validator).
_MODEL_ONLY_KEY = "x-avalanche-model-only"
# On the rule check_run_input adds for a required field with several names.
_FIELD_KEY = "x-avalanche-field"
# On a model whose text fields also take numbers (``coerce_numbers_to_str``).
_NUMBERS_AS_TEXT_KEY = "x-avalanche-numbers-as-text"


def run_input_schema(input_type: type | None) -> dict[str, Any]:
    """The input JSON schema every host records for a workflow, for check_run_input.

    Beside the model's own JSON schema it notes what JSON Schema cannot say: the
    other names a field accepts (aliases, ``populate_by_name``) and the values
    only the model can judge, because a validator runs before the type check.
    """
    if input_type is None:
        schema: dict[str, Any] = {"type": "object", "additionalProperties": True}
    else:
        schema = input_type.model_json_schema(schema_generator=_input_schema_generator())
    schema["$schema"] = "https://json-schema.org/draft/2020-12/schema"
    schema[_CHECK_VERSION_KEY] = _CHECK_VERSION
    return schema


@functools.cache
def _input_schema_generator() -> type:
    from pydantic import AliasChoices, AliasPath
    from pydantic.json_schema import GenerateJsonSchema

    def model_only(schema: Any) -> Any:
        return {**schema, _MODEL_ONLY_KEY: True}

    def accepted_names(name: str, field: Any, config: Mapping[str, Any]) -> tuple[list, bool]:
        """Every key the model reads the field from, and whether one is a path."""
        names: list[Any] = []
        path = False
        alias = field.validation_alias if field.validation_alias is not None else field.alias
        if alias is not None and config.get("validate_by_alias", True):
            choices = alias.choices if isinstance(alias, AliasChoices) else [alias]
            for choice in choices:
                if isinstance(choice, AliasPath):
                    names.append(choice.path[0])
                    path = path or len(choice.path) > 1
                else:
                    names.append(choice)
        if alias is None or config.get("populate_by_name") or config.get("validate_by_name"):
            names.append(name)
        return list(dict.fromkeys(names)), path

    class InputSchema(GenerateJsonSchema):
        def function_before_schema(self, schema: Any) -> Any:
            return model_only(super().function_before_schema(schema))

        def function_wrap_schema(self, schema: Any) -> Any:
            return model_only(super().function_wrap_schema(schema))

        def function_plain_schema(self, schema: Any) -> Any:
            return model_only(super().function_plain_schema(schema))

        # Their aliases are not listed for the check, so only the model judges them.
        def dataclass_schema(self, schema: Any) -> Any:
            fields = schema["schema"].get("fields", [])
            json_schema = super().dataclass_schema(schema)
            aliased = any("validation_alias" in field for field in fields)
            return model_only(json_schema) if aliased else json_schema

        def typed_dict_schema(self, schema: Any) -> Any:
            fields = schema.get("fields", {}).values()
            json_schema = super().typed_dict_schema(schema)
            aliased = any("validation_alias" in field for field in fields)
            return model_only(json_schema) if aliased else json_schema

        def model_schema(self, schema: Any) -> Any:
            json_schema = super().model_schema(schema)
            model = schema["cls"]
            if model.model_config.get("coerce_numbers_to_str"):
                json_schema[_NUMBERS_AS_TEXT_KEY] = True
            properties = json_schema.get("properties")
            if not isinstance(properties, dict):
                return json_schema
            names: dict[str, list[Any]] = {}
            for name, field in model.model_fields.items():
                accepted, path = accepted_names(name, field, model.model_config)
                key = next(
                    (item for item in (*accepted, field.alias, name) if item in properties),
                    None,
                )
                if key is None:
                    continue
                if path:
                    properties[key] = model_only(properties[key])
                if accepted != [key]:
                    names[key] = accepted
            if names:
                json_schema[_NAMES_KEY] = names
            return json_schema

    return InputSchema


def _checkable(node: Any) -> Any:
    """The schema check_run_input applies: names widened, model-only values open."""
    if isinstance(node, list):
        return [_checkable(item) for item in node]
    if not isinstance(node, dict):
        return node
    if node.get(_MODEL_ONLY_KEY) is True:
        return {}
    result = {key: _checkable(value) for key, value in node.items()}
    if result.pop(_NUMBERS_AS_TEXT_KEY, None) is True and isinstance(
        result.get("properties"), dict
    ):
        result["properties"] = {
            key: _text_takes_numbers(value) for key, value in result["properties"].items()
        }
    names = result.pop(_NAMES_KEY, None)
    if not isinstance(names, dict):
        return result
    properties = dict(result.get("properties", {}))
    required = list(result.get("required", []))
    rules = list(result.get("allOf", []))
    for key, accepted in names.items():
        schema = properties.pop(key, {})
        for name in accepted:
            properties[name] = schema
        if key in required:
            required.remove(key)
            either = [{"required": [name]} for name in accepted]
            rules.append({"anyOf": either, _FIELD_KEY: key})
    result["properties"] = properties
    result["required"] = required
    if rules:
        result["allOf"] = rules
    return result


def _text_takes_numbers(node: Any) -> Any:
    """A field schema whose text values may also be numbers; nested models keep theirs."""
    if isinstance(node, list):
        return [_text_takes_numbers(item) for item in node]
    if not isinstance(node, dict):
        return node
    result = dict(node)
    if result.get("type") == "string":
        result["type"] = ["string", "number"]
    for key in ("anyOf", "oneOf", "allOf", "items", "prefixItems", "additionalProperties"):
        if key in result:
            result[key] = _text_takes_numbers(result[key])
    return result


def is_checked_input_schema(input_schema: Mapping[str, Any] | None) -> bool:
    """Whether run_input_schema made this schema, so check_run_input applies it.

    A host keeps its earlier rule for a schema recorded before this check existed.
    """
    return input_schema is not None and input_schema.get(_CHECK_VERSION_KEY) == _CHECK_VERSION


def check_run_input(input_schema: str | Mapping[str, Any], raw_input: Any) -> None:
    """Raise RunInputInvalidError when the input fails the workflow's input schema.

    ``input_schema`` is the schema ``run_input_schema`` made for the workflow, as a
    JSON document or a mapping; any other schema (an empty one, or one recorded
    before this check existed) accepts everything. ``raw_input`` is the
    JSON form of the input (``None`` for none). The check only refuses input the
    model certainly refuses: values Pydantic converts in lax mode (``"5"`` for an
    integer, a timestamp for a datetime) pass, and duplicates in a set do too.
    A value that is not JSON (a ``File`` or bytes an in-process caller built) is
    left to the model.

    Cost: the schema is compiled once per distinct schema (cached); each check
    walks the input once, without reading files or importing workflow code.
    """
    if isinstance(input_schema, Mapping):
        input_schema = json.dumps(input_schema, sort_keys=True, separators=(",", ":"))
    if not input_schema:
        return
    checked = _input_validator(input_schema)
    if checked is None:
        return
    validator, title = checked
    found: dict[str, None] = {}
    for error in validator.iter_errors(_json_form({} if raw_input is None else raw_input)):
        if _holds_host_value(error.instance):
            continue
        for problem in _problems(error):
            found.setdefault(problem)
    if not found:
        return
    problems = list(found)
    parts = problems[:_MAX_REPORTED_ERRORS]
    if len(problems) > _MAX_REPORTED_ERRORS:
        parts.append(f"and {len(problems) - _MAX_REPORTED_ERRORS} more")
    suffix = f" ({title})" if title else ""
    raise RunInputInvalidError(f"The run's input is invalid: {'; '.join(parts)}{suffix}")


class _HostValue:
    """Stands for a value that is not JSON, which only the model can judge."""


_HOST_VALUE = _HostValue()


def _json_form(value: Any) -> Any:
    if value is None or isinstance(value, str | bool | int | float):
        return value
    if isinstance(value, Mapping):
        return {key: _json_form(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_json_form(item) for item in value]
    return _HOST_VALUE


def _holds_host_value(value: Any) -> bool:
    if value is _HOST_VALUE:
        return True
    if isinstance(value, dict):
        return any(_holds_host_value(item) for item in value.values())
    if isinstance(value, list):
        return any(_holds_host_value(item) for item in value)
    return False


# Strings Pydantic's lax mode reads as a boolean.
_BOOLEAN_WORDS = frozenset(
    {"0", "off", "f", "false", "n", "no", "1", "on", "t", "true", "y", "yes"}
)
# String formats whose Python types also accept a number (a timestamp or seconds).
_NUMBER_FORMATS = frozenset({"date-time", "date", "time", "duration"})
_TYPE_NAMES = {
    "string": "a valid string",
    "integer": "a valid integer",
    "number": "a valid number",
    "boolean": "a valid boolean",
    "array": "a valid list",
    "object": "a valid dictionary",
    "null": "None",
}


def _number_text(value: str) -> float | None:
    try:
        return float(value.strip())
    except ValueError:
        return None


def _is_integer(_checker: Any, value: Any) -> bool:
    if isinstance(value, bool | int):
        return True
    if isinstance(value, float):
        return value.is_integer()
    if isinstance(value, str):
        number = _number_text(value)
        return number is not None and number.is_integer()
    return False


def _is_number(_checker: Any, value: Any) -> bool:
    if isinstance(value, bool | int | float):
        return True
    return isinstance(value, str) and _number_text(value) is not None


def _is_boolean(_checker: Any, value: Any) -> bool:
    if isinstance(value, bool):
        return True
    if isinstance(value, int | float):
        return value in (0, 1)
    return isinstance(value, str) and value.strip().lower() in _BOOLEAN_WORDS


@functools.lru_cache(maxsize=64)
def _input_validator(input_schema: str) -> tuple[Any, str] | None:
    from jsonschema import Draft202012Validator, validators

    base = Draft202012Validator
    default_type = base.VALIDATORS["type"]
    default_pattern = base.VALIDATORS["pattern"]

    def type_(validator: Any, types: Any, instance: Any, schema: Any) -> Iterator[Any]:
        if (
            schema.get("format") in _NUMBER_FORMATS
            and isinstance(instance, int | float)
            and not isinstance(instance, bool)
        ):
            return
        yield from default_type(validator, types, instance, schema)

    def pattern(validator: Any, value: Any, instance: Any, schema: Any) -> Iterator[Any]:
        # Pydantic's regex engine accepts patterns Python's may not; leave those to it.
        try:
            re.compile(value)
        except re.error:
            return
        yield from default_pattern(validator, value, instance, schema)

    def accept(*_args: Any) -> Iterator[Any]:
        return iter(())

    def text(default: Any) -> Any:
        def check(validator: Any, value: Any, instance: Any, schema: Any) -> Iterator[Any]:
            # A model that strips whitespace checks the stripped text.
            errors = list(default(validator, value, instance, schema))
            if errors and isinstance(instance, str) and instance.strip() != instance:
                errors = list(default(validator, value, instance.strip(), schema))
            yield from errors

        return check

    default_max_items = base.VALIDATORS["maxItems"]

    def max_items(validator: Any, value: Any, instance: Any, schema: Any) -> Iterator[Any]:
        # A set counts its items once duplicates are gone.
        if isinstance(instance, list) and schema.get("uniqueItems") is True:
            distinct = {json.dumps(item, sort_keys=True, default=str) for item in instance}
            instance = list(distinct)
        yield from default_max_items(validator, value, instance, schema)

    def numeric(keyword: str) -> Any:
        default = base.VALIDATORS[keyword]

        def check(validator: Any, value: Any, instance: Any, schema: Any) -> Iterator[Any]:
            # A number given as text is compared as the number the model reads.
            if isinstance(instance, str):
                instance = _number_text(instance)
                if instance is None:
                    return
            yield from default(validator, value, instance, schema)

        return check

    def choice(keyword: str) -> Any:
        default = base.VALIDATORS[keyword]

        def check(validator: Any, value: Any, instance: Any, schema: Any) -> Iterator[Any]:
            # An int enum or literal given as text matches the number the model reads.
            if isinstance(instance, str):
                number = _number_text(instance)
                allowed = value if keyword == "enum" else [value]
                numbers = [
                    item
                    for item in allowed
                    if isinstance(item, int | float) and not isinstance(item, bool)
                ]
                if number is not None and number in numbers:
                    return
            yield from default(validator, value, instance, schema)

        return check

    checker = base.TYPE_CHECKER.redefine_many(
        {"integer": _is_integer, "number": _is_number, "boolean": _is_boolean}
    )
    lax = validators.extend(
        base,
        validators={
            "type": type_,
            "pattern": text(pattern),
            "minLength": text(base.VALIDATORS["minLength"]),
            "maxLength": text(base.VALIDATORS["maxLength"]),
            "maxItems": max_items,
            "uniqueItems": accept,
            # A discriminated union picks its branch by tag; matching more is fine.
            "oneOf": base.VALIDATORS["anyOf"],
            "enum": choice("enum"),
            "const": choice("const"),
            **{keyword: numeric(keyword) for keyword in _BOUNDS},
        },
        type_checker=checker,
    )
    schema = json.loads(input_schema)
    if not isinstance(schema, dict) or schema.get(_CHECK_VERSION_KEY) != _CHECK_VERSION:
        return None
    title = schema.get("title")
    from referencing import Registry

    # Local references only: a host may check a schema a user recorded.
    return lax(_checkable(schema), registry=Registry()), title if isinstance(title, str) else ""


def _location(path: Any, *more: Any) -> str:
    return ".".join(str(part) for part in (*path, *more))


def _quoted(value: Any) -> str:
    return repr(value) if isinstance(value, str) else json.dumps(value)


def _choices(values: list[Any]) -> str:
    quoted = [_quoted(value) for value in values]
    if len(quoted) < 2:
        return "".join(quoted)
    return f"{', '.join(quoted[:-1])} or {quoted[-1]}"


def _plural(count: Any, word: str) -> str:
    return f"{count} {word}" if count == 1 else f"{count} {word}s"


def _problems(error: Any) -> Iterator[str]:
    """``field: reason`` in the model's own words; never the input values."""
    path = list(error.absolute_path)
    keyword = error.validator
    expected = error.validator_value
    instance = error.instance
    schema = error.schema if isinstance(error.schema, dict) else {}
    if keyword == "required":
        for name in expected:
            if isinstance(instance, dict) and name not in instance:
                yield f"{_location(path, name)}: Field required"
        return
    if keyword in ("additionalProperties", "unevaluatedProperties"):
        declared = schema.get("properties", {})
        patterns = [re.compile(item) for item in schema.get("patternProperties", {})]
        for name in instance:
            if name not in declared and not any(item.search(name) for item in patterns):
                yield f"{_location(path, name)}: Extra inputs are not permitted"
        return
    if keyword == "anyOf" and isinstance(schema.get(_FIELD_KEY), str):
        yield f"{_location(path, schema[_FIELD_KEY])}: Field required"
        return
    if keyword in ("anyOf", "oneOf") and error.context:
        # An optional field's null branch says nothing about the value given.
        branches: dict[Any, list[Any]] = {}
        for child in error.context:
            branch = child.relative_schema_path[0]
            if expected[branch] != {"type": "null"}:
                branches.setdefault(branch, []).append(child)
        if len(branches) == 1:
            for child in next(iter(branches.values())):
                yield from _problems(child)
            return
    reason = _reason(keyword, expected)
    location = _location(path)
    yield f"{location}: {reason}" if location else reason


def _reason(keyword: str, expected: Any) -> str:
    if keyword == "type":
        names = [expected] if isinstance(expected, str) else list(expected)
        named = [_TYPE_NAMES.get(name, name) for name in names if name != "null"] or ["None"]
        return f"Input should be {' or '.join(named)}"
    if keyword == "enum":
        return f"Input should be {_choices(list(expected))}"
    if keyword == "const":
        return f"Input should be {_quoted(expected)}"
    if keyword == "pattern":
        return f"String should match pattern {_quoted(expected)}"
    if keyword in _COUNTED:
        text, unit = _COUNTED[keyword]
        return f"{text} {_plural(expected, unit)}"
    if keyword in _REASONS:
        return f"{_REASONS[keyword]} {expected}" if keyword in _BOUNDS else _REASONS[keyword]
    return f"Input fails the schema's {keyword!r} rule"


_BOUNDS = frozenset(
    {"minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf"}
)
_REASONS = {
    "minimum": "Input should be greater than or equal to",
    "maximum": "Input should be less than or equal to",
    "exclusiveMinimum": "Input should be greater than",
    "exclusiveMaximum": "Input should be less than",
    "multipleOf": "Input should be a multiple of",
    "anyOf": "Input should match one of the allowed types",
    "oneOf": "Input should match one of the allowed types",
    "not": "Input is not allowed",
}
_COUNTED = {
    "minLength": ("String should have at least", "character"),
    "maxLength": ("String should have at most", "character"),
    "minItems": ("List should have at least", "item"),
    "maxItems": ("List should have at most", "item"),
    "minProperties": ("Dictionary should have at least", "item"),
    "maxProperties": ("Dictionary should have at most", "item"),
}
