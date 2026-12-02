"""Frames at step boundaries: parameters read by annotation, stored values restored.

A step receives a frame as its parameter annotation asks (whole, ``Chunks[T]``,
``pl.LazyFrame``), whether the upstream value is still in memory or comes back
from storage as a ``FrameRef`` (a reused or resumed step). A stored value is
rebuilt against the producing step's return annotation: a frame returned alone
stays a reference until a consumer reads it; a frame inside a model, dataclass
or container is read whole, because the model holds the frame itself.
"""

from __future__ import annotations

import inspect
import sys
import types
from collections.abc import Callable, Mapping
from functools import wraps
from typing import Any, Union, get_args, get_origin

from pydantic import BaseModel, ConfigDict, TypeAdapter
from pydantic_core import PydanticSerializationError

from ._io import Chunks, is_frame_value, read_frame
from ._models import FrameRef
from ._scope import require_frame_scope

_EMPTY = inspect.Parameter.empty
_UNION_ORIGINS = (Union, types.UnionType)


def is_frame_annotation(annotation: object) -> bool:
    """Whether a parameter or return annotation names a frame (or ``Chunks`` of one)."""
    if get_origin(annotation) is Chunks:
        return True
    polars = sys.modules.get("polars")
    if polars is not None and annotation in (polars.DataFrame, polars.LazyFrame):
        return True
    pyarrow = sys.modules.get("pyarrow")
    if pyarrow is not None and annotation in (pyarrow.Table, pyarrow.RecordBatch):
        return True
    dataframely = sys.modules.get("dataframely")
    return dataframely is not None and get_origin(annotation) is dataframely.DataFrame


def annotation_has_frames(annotation: object, _seen: frozenset[int] = frozenset()) -> bool:
    """Whether a frame appears anywhere in an annotation, model fields included."""
    if is_frame_annotation(annotation):
        return True
    if id(annotation) in _seen:
        return False
    seen = _seen | {id(annotation)}
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return any(
            annotation_has_frames(field.annotation, seen)
            for field in annotation.model_fields.values()
        )
    return any(annotation_has_frames(arg, seen) for arg in get_args(annotation))


def frame_fallback(value: object) -> object:
    """Pydantic ``fallback=``: store a frame met while dumping JSON, give its reference.

    Used on every JSON dump of a step value (result codec, saved step outputs), so a
    frame inside a model, dataclass or container is stored like one returned alone.
    Anything else pydantic cannot serialize is refused as without a fallback.
    """
    if not is_frame_value(value):
        raise PydanticSerializationError(f"Unable to serialize unknown type: {type(value)!r}")
    return require_frame_scope().store_frame(value).model_dump(mode="json")


def frame_ref_of(data: object) -> FrameRef | None:
    """The reference ``data`` is, as decoded (``FrameRef``) or saved (its JSON)."""
    if isinstance(data, FrameRef):
        return data
    if type(data) is dict and data.get("kind") == "frame":
        return FrameRef.model_validate(data)
    return None


def restore_frames(annotation: object, data: object) -> object:
    """Rebuild frames in a stored value against the annotation that produced it.

    Returns a ``FrameRef`` for a frame returned alone (no annotation, or a frame
    annotation); otherwise ``data`` with every nested reference read whole, ready
    for ``frame_type_adapter(annotation)``.
    """
    ref = frame_ref_of(data)
    if ref is not None and (annotation in (_EMPTY, object) or is_frame_annotation(annotation)):
        return ref
    return _read_nested(annotation, data)


def restore_step_value(annotation: object, data: object) -> object:
    """A stored step output rebuilt for its consumers, against its step's return annotation.

    Every host restores saved outputs with this rule: a frame returned alone stays a
    ``FrameRef`` its consumer reads by its own parameter annotation; a value holding
    frames is validated with them read whole. A value with no frame is unchanged.
    """
    if annotation_has_frames(annotation):
        restored = restore_frames(annotation, data)
        if isinstance(restored, FrameRef):
            return restored
        return frame_type_adapter(annotation).validate_python(restored)
    if annotation in (_EMPTY, object):
        return frame_ref_of(data) or data
    return data


def frame_type_adapter(annotation: object) -> TypeAdapter[Any]:
    """A validator for an annotation holding frames, which pydantic sees as arbitrary types."""
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return TypeAdapter(annotation)
    return TypeAdapter(annotation, config=ConfigDict(arbitrary_types_allowed=True))


def with_frame_arguments(
    actual_fn: Callable[..., object], fn: Callable[..., object]
) -> Callable[..., object]:
    """Wrap a step call so each frame argument arrives as its parameter asks.

    Conversion runs inside the call, in the step's own thread. Arguments that are
    neither frames nor references pass through untouched.
    """
    parameters = tuple(inspect.signature(fn, eval_str=True).parameters.values())
    positional = [
        parameter
        for parameter in parameters
        if parameter.kind
        in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    var_positional = next(
        (p for p in parameters if p.kind is inspect.Parameter.VAR_POSITIONAL), None
    )
    by_name = {
        p.name: p
        for p in parameters
        if p.kind not in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
    }
    var_keyword = next((p for p in parameters if p.kind is inspect.Parameter.VAR_KEYWORD), None)

    def positional_annotation(index: int) -> object:
        if index < len(positional):
            return positional[index].annotation
        return _EMPTY if var_positional is None else var_positional.annotation

    def keyword_annotation(name: str) -> object:
        if name in by_name:
            return by_name[name].annotation
        return _EMPTY if var_keyword is None else var_keyword.annotation

    @wraps(actual_fn)
    def call(*args: object, **kwargs: object) -> object:
        converted_args = [
            _argument(value, positional_annotation(index)) for index, value in enumerate(args)
        ]
        converted_kwargs = {
            name: _argument(value, keyword_annotation(name)) for name, value in kwargs.items()
        }
        return actual_fn(*converted_args, **converted_kwargs)

    return call


def _argument(value: object, annotation: object) -> object:
    ref = value if isinstance(value, FrameRef) else None
    if ref is not None:
        if annotation in (_EMPTY, object) or is_frame_annotation(annotation):
            return read_frame(ref, require_frame_scope().store, annotation)
        return value
    if not is_frame_annotation(annotation) or not is_frame_value(value):
        return value
    if _fits_in_memory(value, annotation):
        return value
    dataframely = sys.modules.get("dataframely")
    if dataframely is not None and get_origin(annotation) is dataframely.DataFrame:
        (schema,) = get_args(annotation)
        return schema.validate(value)
    # Chunks, a lazy scan, or another frame type: read the stored copy.
    scope = require_frame_scope()
    return read_frame(scope.store_frame(value), scope.store, annotation)


def _fits_in_memory(value: object, annotation: object) -> bool:
    return isinstance(annotation, type) and type(value) is annotation


def _read_nested(annotation: object, data: object) -> object:
    ref = frame_ref_of(data)
    if ref is not None:
        if is_frame_annotation(annotation):
            return read_frame(ref, require_frame_scope().store, annotation)
        return data
    origin = get_origin(annotation)
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        if type(data) is not dict:
            return data
        restored: dict[str, object] = dict(data)
        for name, field in annotation.model_fields.items():
            for key in {name, field.alias or name}:
                if key in restored:
                    restored[key] = _read_nested(field.annotation, restored[key])
        return restored
    if origin in _UNION_ORIGINS:
        for option in get_args(annotation):
            if annotation_has_frames(option):
                return _read_nested(option, data)
        return data
    if origin in (list, set, frozenset) and type(data) is list:
        (item,) = get_args(annotation) or (_EMPTY,)
        return [_read_nested(item, element) for element in data]
    if origin is tuple and type(data) in (list, tuple):
        args = get_args(annotation)
        if len(args) == 2 and args[1] is Ellipsis:
            return [_read_nested(args[0], element) for element in data]
        return [_read_nested(arg, element) for arg, element in zip(args, data, strict=False)]
    if origin in (dict, Mapping) and type(data) is dict:
        args = get_args(annotation)
        value_annotation = args[1] if len(args) == 2 else _EMPTY
        return {key: _read_nested(value_annotation, element) for key, element in data.items()}
    return data
