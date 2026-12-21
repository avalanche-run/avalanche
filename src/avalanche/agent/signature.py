"""Native DSPy signatures exposed through Avalanche's agent API."""

from __future__ import annotations

from typing import Any

try:
    import dspy
except ModuleNotFoundError as exc:
    if exc.name == "dspy":
        from .._optional import import_optional

        import_optional("dspy", extra="agents", feature="Agent")
    raise
from dspy.signatures.signature import SignatureMeta, _default_instructions

# These are provider-native field descriptors. Re-exporting them gives class
# declarations the exact semantics users already expect from DSPy.
InputField = dspy.InputField
OutputField = dspy.OutputField


class _AvalancheSignatureMeta(SignatureMeta):
    def __new__(
        mcs,  # noqa: N804 - metaclass __new__ receives the metaclass, not a class
        name: str,
        bases: tuple[type, ...],
        namespace: dict[str, Any],
        **kwargs: Any,
    ) -> Any:
        cls = super().__new__(mcs, name, bases, namespace, **kwargs)
        # DSPy gives a class without a docstring its base's docstring as instructions.
        # ava.Signature's own docstring documents this class, not a task: such a
        # contract gets DSPy's default instructions, as a plain dspy.Signature does.
        base = globals().get("Signature")
        inherited = namespace.get("__doc__") is None
        if base is not None and inherited and cls.__doc__ == base.__doc__:
            cls.__doc__ = _default_instructions(cls)
        return cls

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        # Dynamic shorthand. DSPy's own SignatureMeta special-cases only its
        # concrete Signature base, so construct its class explicitly here.
        if self is Signature:
            return dspy.make_signature(*args, **kwargs)
        return super().__call__(*args, **kwargs)


class Signature(dspy.Signature, metaclass=_AvalancheSignatureMeta):
    """Base class for typed agent contracts and factory for string contracts.

    Class form::

        class Audit(Signature):
            \"\"\"Audit a supplied document.\"\"\"
            document: str = InputField()
            report: Report = OutputField()

    Dynamic form::

        Signature("document: str -> report: str", "Audit the document.")

    Tools are configured on ``ava.agent.step(...)`` or ``@ava.agent_step(...)``;
    the model, skills and other settings belong to the step's ``runtime=``.
    """


def signature_description(signature: type[dspy.Signature]) -> str:
    """The contract's own instructions; empty when it has only DSPy's generated default."""
    instructions = str(getattr(signature, "instructions", "") or "")
    return "" if instructions == _default_instructions(signature) else instructions


def resolve_signature(signature: type[dspy.Signature], *, name: str) -> type[dspy.Signature]:
    """Validate an agent contract."""
    if not isinstance(signature, SignatureMeta) or not issubclass(signature, dspy.Signature):
        raise TypeError(
            "agent signature must be an ava.Signature subclass, an inline "
            "ava.agent.Signature(...), or another DSPy Signature class"
        )
    if not signature.output_fields:
        raise TypeError(f"agent signature {signature.__name__} declares no output fields")
    return signature
