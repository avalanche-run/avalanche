"""Bodyful and inline agent workflow nodes."""

from __future__ import annotations

import inspect
import logging
import threading
import time
import types
import uuid
from contextlib import AbstractAsyncContextManager
from contextvars import ContextVar
from functools import update_wrapper
from typing import (
    Any,
    Callable,
    Coroutine,
    DefaultDict,
    Generic,
    Mapping,
    Never,
    Sequence,
    TypeVar,
    Union,
    get_args,
    get_origin,
)

try:
    import dspy
except ModuleNotFoundError as exc:
    if exc.name == "dspy":
        from .._optional import import_optional

        import_optional("dspy", extra="agents", feature="Agent")
    raise
from pydantic import JsonValue, TypeAdapter, ValidationError

from .._agent_evidence import emit_agent_evidence
from ..dag import MapFuture, Node, NodeFuture, NodeType, _workflow_context
from ..evaluations import Evaluations
from ..input_ref import InputRef
from ..integrations.core import (
    NOT_GIVEN,
    Integration,
    IntegrationTool,
    StepAccounts,
    agent_integration_tools,
    bound_integrations,
    step_integrations,
)
from ..policies import NonRetryableError, StepPolicy, UncertaintyPolicy
from ..step_interface import (
    decoration_namespace,
    resolve_step_signature,
    step_interface_from_signature,
)
from .contract import (
    AgentOutputs,
    AgentRequest,
    AgentResult,
    AgentRuntime,
    JsonOutputs,
    PythonOutputs,
    SignatureSpec,
    ToolSpec,
)
from .declaration import (
    AgentDeclaration,
    FieldDeclaration,
    SignatureDeclaration,
    skill_declarations,
    tool_declarations,
)
from .defaults import AgentDefaults, effective_runtime, reject_removed_arguments
from .kinds import RuntimeKind
from .live import AgentEvent, AgentLiveEvent, AgentTraceFinished, AgentTraceUnavailable
from .native import NativeEvent
from .signature import resolve_signature, signature_description
from .skills import Skill
from .trace import AgentTraceHeader, AgentTraceStatus, retained_fields

InputT = TypeVar("InputT")
OutputT = TypeVar("OutputT")


class AgentStepError(RuntimeError):
    """An invalid agent-step declaration or agent-call boundary."""


class AgentStepExecutionError(RuntimeError):
    """An agent invocation failed inside an agent step."""


class AgentOutputError(AgentStepExecutionError):
    """An agent's outputs do not match its step's signature."""


class AgentStepCallError(AgentStepError):
    """An agent step called its injected agent more than once in one execution."""


class AgentRunEndedError(AgentStepExecutionError):
    """A runtime stopped its run because the agent called an ``ends_run`` tool.

    ``result`` is the JSON value the tool returned.
    """

    def __init__(self, step_name: str, tool: str, result: JsonValue) -> None:
        super().__init__(f"agent step {step_name!r}: the agent ended its run with {tool!r}")
        self.tool = tool
        self.result = result


class AgentCouldNotFinishError(AgentStepExecutionError, NonRetryableError):
    """The agent declared that it cannot complete its task, and said why.

    The step fails without retry: another attempt on the same inputs would
    usually reach the same verdict.
    """

    code = "agent_could_not_finish"

    def __init__(self, step_name: str, reason: str) -> None:
        super().__init__(f"agent step {step_name!r}: the agent couldn't finish: {reason}")
        self.reason = reason


_FAIL_STEP = "fail_step"
_FAIL_STEP_REASON_LIMIT = 2000


def fail_step(reason: str) -> str:
    """Declare that you cannot complete this task, and end the run.

    Call this only when, after trying, the task cannot be done: a required
    input is missing, unreadable or contradictory, or the task is impossible
    as asked. Do not call it because you are unsure; give your best answer
    instead. ``reason`` says what is missing or wrong and what you tried.
    """
    reason = reason.strip()
    if not reason:
        raise ValueError("give the reason the task cannot be completed")
    if len(reason) > _FAIL_STEP_REASON_LIMIT:
        raise ValueError(
            f"keep the reason under {_FAIL_STEP_REASON_LIMIT} characters; it has {len(reason)}"
        )
    return reason


_FAIL_STEP_TOOL = ToolSpec(
    name=_FAIL_STEP,
    description=inspect.getdoc(fail_step),
    function=fail_step,
    ends_run=True,
)


_logger = logging.getLogger(__name__)


class _InvocationEvents:
    """Stamps one invocation's evidence and hands it to the current observer.

    Avalanche, not the runtime, numbers live events, and each invocation ends
    with exactly one final trace event.
    """

    def __init__(self, invocation_id: str, runtime_kind: RuntimeKind) -> None:
        self._invocation_id = invocation_id
        self._runtime_kind = runtime_kind
        self._sequence = 0
        self.terminated = False

    async def emit(self, native: NativeEvent | None, common: AgentEvent | None) -> None:
        self.record(native, common)

    def record(self, native: NativeEvent | None, common: AgentEvent | None) -> None:
        """Stamp and send one live event; ``emit`` without the await."""
        if self.terminated:
            raise AgentStepError(
                f"agent invocation {self._invocation_id} sent a live event "
                "after its final trace"
            )
        self._sequence += 1
        emit_agent_evidence(
            AgentLiveEvent(
                invocation_id=self._invocation_id,
                sequence=self._sequence,
                timestamp_ns=time.time_ns(),
                common=common,
                native=native,
            )
        )

    def finished(
        self, header: AgentTraceHeader, *, outputs: AgentOutputs | None, complete: bool
    ) -> None:
        raw = None if outputs is None else _raw_outputs(outputs)
        kept, omitted = (None, ()) if raw is None else retained_fields(raw)
        self._terminate(
            AgentTraceFinished(
                invocation_id=self._invocation_id,
                header=header,
                outputs=kept,
                omitted_outputs=omitted,
                complete=complete,
            )
        )

    def unavailable(
        self,
        *,
        status: AgentTraceStatus,
        error: str,
        external_run_id: str | None,
        complete: bool,
    ) -> None:
        self._terminate(
            AgentTraceUnavailable(
                invocation_id=self._invocation_id,
                runtime_kind=self._runtime_kind,
                status=status,
                error=error,
                external_run_id=external_run_id,
                complete=complete,
            )
        )

    def _terminate(self, terminal: AgentTraceFinished | AgentTraceUnavailable) -> None:
        if self.terminated:
            raise AgentStepError(
                f"agent invocation {self._invocation_id} sent a second final trace"
            )
        self.terminated = True
        emit_agent_evidence(terminal)


def _raw_outputs(outputs: AgentOutputs) -> Mapping[str, object] | None:
    match outputs:
        case PythonOutputs(values=values):
            return values
        case JsonOutputs(text=text):
            # Text that is not a JSON object keeps no outputs; output validation then
            # fails the step with AgentOutputError, after this final event.
            try:
                return _JSON_OBJECT.validate_json(text)
            except ValidationError:
                return None


_JSON_OBJECT: TypeAdapter[dict[str, JsonValue]] = TypeAdapter(dict[str, JsonValue])


_WORKFLOW_AGENT_DEFAULTS: ContextVar[AgentDefaults] = ContextVar(
    "avalanche_agent_workflow_defaults", default=AgentDefaults()
)


class Agent:
    """Injected callable that executes its step's explicit Signature."""

    def __init__(
        self,
        *,
        signature: type[dspy.Signature],
        step_name: str,
        runtime: AgentRuntime | None = None,
        tools: tuple[Callable[..., Any], ...] = (),
        skills: Sequence[Skill] = (),
        integration_tools: tuple[IntegrationTool, ...] = (),
        allow_failure: bool = True,
    ) -> None:
        self._signature_declaration = signature
        # Whether the agent is offered fail_step; the step checked the name is free.
        self._allow_failure = allow_failure
        self._step_name = step_name
        # PredictRLM when no runtime is given; built lazily, so nothing loads here.
        self._runtime = runtime
        self._declared_tools = tools
        # Its integrations' tools, each named ``<integration>__<tool>``.
        self._integration_tools = integration_tools
        self._skills = _step_skills("ava.Agent", skills)
        self._signature: SignatureSpec | None = None
        self._tools: tuple[ToolSpec, ...] = ()
        # Trace capture, live events, evaluations and run views all assume one
        # invocation per step execution; this flag is the single owner of that rule.
        self._call_lock = threading.Lock()
        self._called = False

    @property
    def called(self) -> bool:
        """Whether this step execution has already used its one agent call."""
        with self._call_lock:
            return self._called

    def __call__(self, **inputs: Any) -> Coroutine[None, None, AgentResult]:
        """Run the agent and return its validated outputs with the invocation's trace.

        Each step execution may call its agent once. The call is claimed here,
        when the coroutine is created and before any model work, so a second call
        raises ``AgentStepCallError`` whether it is sequential, in a loop,
        concurrent, or from another thread.
        """
        from avalanche._dataflow import refuse_agent_in_table

        refuse_agent_in_table(self._step_name)
        with self._call_lock:
            if self._called:
                raise AgentStepCallError(
                    f"agent step {self._step_name!r} called its agent more than once. "
                    "An agent step may call its agent only once per execution: give that "
                    "single call all the instructions it needs, or split the work into "
                    "separate agent steps."
                )
            self._called = True
        return self._invoke(**inputs)

    async def _invoke(self, **inputs: Any) -> AgentResult:
        signature = self._resolve_signature()
        self._validate_input_names(signature.dspy_signature, inputs)
        try:
            validated_inputs = signature.input_model.model_validate(inputs)
        except ValidationError as exc:
            raise AgentStepError(f"agent step {self._step_name!r}: {exc}") from exc
        request = AgentRequest(
            invocation_id=uuid.uuid4().hex,
            step_name=self._step_name,
            signature=signature,
            inputs=validated_inputs,
            tools=self._tools,
            skills=self._skills,
        )
        if self._runtime is None:
            from ..runtimes.predict_rlm import PredictRLM

            self._runtime = PredictRLM()
        events = _InvocationEvents(request.invocation_id, self._runtime.kind)
        try:
            outcome = await self._runtime.invoke(request, events)
        except AgentRunEndedError as ended:
            # Avalanche's own fail_step tool is the only tool that ends a run; it
            # returned the reason it checked.
            if ended.tool != _FAIL_STEP or not isinstance(ended.result, str):
                raise
            raise AgentCouldNotFinishError(self._step_name, ended.result) from ended
        if not events.terminated:
            raise AgentStepError(
                f"agent step {self._step_name!r}: runtime {self._runtime.kind!r} "
                "returned without sending its final trace"
            )
        # The runtime has already sent its terminal trace, so a mismatch is
        # recorded before the step fails, and no evaluation is submitted.
        try:
            outputs = signature.validate_outputs(outcome.outputs)
        except ValidationError as exc:
            raise AgentOutputError(
                f"agent step {self._step_name!r} returned outputs that do not match "
                f"{_describe_signature(signature.dspy_signature)}: {exc}"
            ) from exc
        result = AgentResult(outputs=outputs, trace=outcome.trace)

        # Resolve process-local state only in the executing worker. Existing
        # observers have already applied their own strict/error policy.
        from avalanche.evaluation_capture import _STEP_EVALUATION_CAPTURE

        capture = _STEP_EVALUATION_CAPTURE.get()
        if capture is not None:
            capture.submit(validated_inputs, result.outputs, result.trace)
        return result

    def _resolve_signature(self) -> SignatureSpec:
        if self._signature is None:
            signature = SignatureSpec.from_dspy(
                resolve_signature(self._signature_declaration, name=self._step_name)
            )
            tools = tuple(
                ToolSpec(
                    name=_callable_name(tool),
                    description=inspect.getdoc(tool),
                    function=tool,
                )
                for tool in self._declared_tools
            ) + tuple(
                ToolSpec(
                    name=tool.name,
                    description=tool.description,
                    function=tool.function,
                    input_schema=None if tool.input_schema is None else dict(tool.input_schema),
                    service=tool.service,
                )
                for tool in self._integration_tools
            )
            if self._allow_failure:
                tools += (_FAIL_STEP_TOOL,)
            self._signature, self._tools = signature, tools
        return self._signature

    def _validate_input_names(
        self, dspy_signature: type[dspy.Signature], inputs: Mapping[str, Any]
    ) -> None:
        expected = set(dspy_signature.input_fields)
        received = set(inputs)
        missing = sorted(expected - received)
        unexpected = sorted(received - expected)
        if missing or unexpected:
            problems: list[str] = []
            if missing:
                problems.append(f"missing input fields {missing}")
            if unexpected:
                problems.append(f"unexpected input fields {unexpected}")
            raise AgentStepError(
                f"agent step {self._step_name!r}: " + "; ".join(problems) + "."
            )


class _AgentStepSpec(Generic[InputT, OutputT]):
    """Immutable declaration data plus per-invocation runtime binding."""

    def __init__(
        self,
        step_name: str,
        *,
        signature: type[dspy.Signature],
        runtime: AgentRuntime | None,
        tools: tuple[Callable[..., Any], ...],
        skills: tuple[Skill, ...],
        public_signature: inspect.Signature,
        evaluations: Evaluations[InputT, OutputT] | None,
        integrations: tuple[Integration, ...] = (),
        allow_failure: bool = True,
    ) -> None:
        if not isinstance(allow_failure, bool):
            raise TypeError(f"agent step {step_name!r}: allow_failure must be True or False")
        if allow_failure and any(_callable_name(tool) == _FAIL_STEP for tool in tools):
            raise AgentStepError(
                f"agent step {step_name!r}: the tool name {_FAIL_STEP!r} is reserved for "
                "declaring failure; rename the step's tool, or pass allow_failure=False"
            )
        self.allow_failure = allow_failure
        self.step_name = step_name
        self.signature = signature
        self.runtime = runtime
        self.tools = tools
        self.skills = skills
        self.integrations = integrations
        self.public_signature = public_signature
        self.evaluations = evaluations

    def integration_tools(
        self, accounts: StepAccounts
    ) -> AbstractAsyncContextManager[tuple[IntegrationTool, ...]]:
        """The step's integration tools while it runs; its MCP servers stay connected."""
        return agent_integration_tools(
            self.integrations,
            accounts,
            own_tools=tuple(_callable_name(tool) for tool in self.tools),
        )

    def make_agent(self, integration_tools: tuple[IntegrationTool, ...] | None = None) -> Agent:
        """Build the step's agent; ``integration_tools`` are its integrations' tools."""
        if integration_tools is None:
            if self.integrations:
                raise AgentStepError(
                    f"agent step {self.step_name!r} declares integrations; its agent is "
                    "built inside the running step, where their accounts are bound"
                )
            integration_tools = ()
        return Agent(
            signature=self.signature,
            step_name=self.step_name,
            runtime=effective_runtime(self.runtime, _WORKFLOW_AGENT_DEFAULTS.get()),
            tools=self.tools,
            skills=self.skills,
            integration_tools=integration_tools,
            allow_failure=self.allow_failure,
        )

    def field_schema_metadata(self) -> dict[str, list[dict[str, str]]]:
        """Serialize only the declared invocation field schemas."""
        signature = resolve_signature(self.signature, name=self.step_name)
        return {
            "inputs": _serialize_signature_fields(signature.input_fields, type_key="type"),
            "outputs": _serialize_signature_fields(signature.output_fields, type_key="type"),
        }

    def signature_instruction_line(self) -> str:
        """Return the first non-empty line of the signature's own instructions."""
        signature = resolve_signature(self.signature, name=self.step_name)
        instructions = signature_description(signature)
        return next(
            (line.strip() for line in instructions.splitlines() if line.strip()),
            "",
        )

    def declaration(self, workflow_defaults: AgentDefaults | None = None) -> AgentDeclaration:
        """Describe the step statically, without building a predictor."""
        signature = resolve_signature(self.signature, name=self.step_name)
        default = (workflow_defaults or AgentDefaults()).runtime
        step_runtime = self.runtime
        if step_runtime is None:
            from ..runtimes.predict_rlm import PredictRLM

            # A step without a runtime declares as an empty PredictRLM merged over
            # a PredictRLM default, so models are attributed to the workflow.
            if default is None or default.kind == PredictRLM.kind:
                step_runtime = PredictRLM()
            else:
                step_runtime = default
                default = None
        if default is not None and default.kind == step_runtime.kind:
            runtime_declaration = step_runtime.declaration(workflow_default=default)
        else:
            runtime_declaration = step_runtime.declaration(workflow_default=None)
        return AgentDeclaration(
            signature=SignatureDeclaration(
                name=getattr(signature, "__name__", type(signature).__name__),
                instructions=signature_description(signature),
                inputs=_field_declarations(signature.input_fields),
                outputs=_field_declarations(signature.output_fields),
            ),
            tools=tool_declarations(
                {_callable_name(tool): tool for tool in self.tools}
                | ({_FAIL_STEP: fail_step} if self.allow_failure else {})
            ),
            skills=skill_declarations(self.skills),
            runtime=runtime_declaration,
        )

    def with_workflow_defaults(
        self,
        fn: Callable[..., Any],
        defaults: AgentDefaults | None,
        *,
        classifier_defaults: Mapping[str, JsonValue] | None = None,
    ) -> Callable[..., Any]:
        owned_classifier_defaults = dict(classifier_defaults or {})

        async def bound(*args: Any, **kwargs: Any) -> Any:
            # Resolve process-local state when the step executes.
            from avalanche.agent.steps import _WORKFLOW_AGENT_DEFAULTS
            from avalanche.classifier.classifier_step import _WORKFLOW_CLASSIFIER_DEFAULTS

            token = _WORKFLOW_AGENT_DEFAULTS.set(defaults or AgentDefaults())
            classifier_token = _WORKFLOW_CLASSIFIER_DEFAULTS.set(owned_classifier_defaults)
            try:
                return await fn(*args, **kwargs)
            finally:
                _WORKFLOW_CLASSIFIER_DEFAULTS.reset(classifier_token)
                _WORKFLOW_AGENT_DEFAULTS.reset(token)

        update_wrapper(bound, fn)
        bound.__signature__ = getattr(fn, "__signature__", inspect.signature(fn))  # type: ignore[attr-defined]
        return bound


def _serialize_signature_fields(
    fields: Mapping[str, Any], *, type_key: str = "annotation"
) -> list[dict[str, str]]:
    return [
        {
            "name": field.name,
            type_key: field.annotation,
            "description": field.description,
        }
        for field in _field_declarations(fields)
    ]


def _field_declarations(fields: Mapping[str, Any]) -> tuple[FieldDeclaration, ...]:
    declarations = []
    for name, field in fields.items():
        extra = getattr(field, "json_schema_extra", None)
        description = getattr(field, "description", None)
        if not isinstance(description, str) and isinstance(extra, Mapping):
            description = extra.get("desc")
        declarations.append(
            FieldDeclaration(
                name=name,
                annotation=_annotation_name(getattr(field, "annotation", Any)),
                description=description if isinstance(description, str) else "",
            )
        )
    return tuple(declarations)


def _annotation_name(annotation: Any) -> str:
    if annotation is Any:
        return "Any"
    if annotation is None or annotation is types.NoneType:
        return "None"
    if isinstance(annotation, str):
        return annotation
    forward_name = getattr(annotation, "__forward_arg__", None)
    if isinstance(forward_name, str):
        return forward_name

    origin = get_origin(annotation)
    if origin is not None:
        args = get_args(annotation)
        if origin in (Union, types.UnionType):
            return " | ".join(_annotation_name(arg) for arg in args)
        origin_name = getattr(origin, "__qualname__", getattr(origin, "__name__", "type"))
        rendered_args = ", ".join(_annotation_name(arg) for arg in args)
        return f"{origin_name}[{rendered_args}]" if rendered_args else origin_name

    return getattr(
        annotation,
        "__qualname__",
        getattr(annotation, "__name__", type(annotation).__name__),
    )


def _callable_name(value: Callable[..., Any]) -> str:
    return str(getattr(value, "__name__", type(value).__name__))


def _reject_nested_agent_decorator() -> None:
    if _workflow_context.get() is not None:
        raise AgentStepError(
            "Agent decorators cannot be declared inside a workflow body; "
            "use ava.agent.step(Signature, inputs=...) for an inline agent."
        )


def _step_configuration(
    *,
    owner: str,
    runtime: object,
    tools: object,
    skills: object,
    removed: Mapping[str, object],
) -> tuple[AgentRuntime | None, tuple[Callable[..., Any], ...], tuple[Skill, ...]]:
    reject_removed_arguments(owner, removed)
    if runtime is not None and not isinstance(runtime, AgentRuntime):
        raise TypeError(
            f"{owner} runtime must be an agent runtime such as "
            f"ava.runtimes.PredictRLM(...), not {type(runtime).__name__}"
        )
    if not isinstance(tools, Sequence) or isinstance(tools, str):
        raise TypeError(f"{owner} tools must be a sequence")
    for tool in tools:
        if not callable(tool):
            raise TypeError(f"{owner} tools must be callable")
    return runtime, tuple(tools), _step_skills(owner, skills)


def _step_skills(owner: str, skills: object) -> tuple[Skill, ...]:
    if not isinstance(skills, Sequence) or isinstance(skills, str):
        raise TypeError(f"{owner} skills must be a sequence of ava.agent.Skill")
    for skill in skills:
        if not isinstance(skill, Skill):
            raise TypeError(
                f"{owner} skills must be ava.agent.Skill objects, not {type(skill).__name__}; "
                "PredictRLM's own skills go in runtime=ava.runtimes.PredictRLM(skills=[...])"
            )
    names = [skill.name for skill in skills]
    duplicates = sorted({name for name in names if names.count(name) > 1})
    if duplicates:
        raise AgentStepError(f"{owner} has several skills named {duplicates}")
    return tuple(skills)


def agent_step(
    signature: Any = None,
    *,
    runtime: AgentRuntime | None = None,
    tools: Sequence[Callable[..., Any]] = (),
    skills: Sequence[Skill] = (),
    connections: Sequence[Integration] = NOT_GIVEN,
    integrations: Sequence[Integration] = NOT_GIVEN,
    evaluations: Evaluations[InputT, OutputT] | None = None,
    retries: int = 7,
    on_uncertain: UncertaintyPolicy = "retry",
    allow_failure: bool = True,
    **removed: object,
) -> Callable[[Callable[..., Any]], Node]:
    """Register a bodyful workflow step with an injected callable Agent.

    The first positional argument is a subclassed ``ava.Signature``, an inline
    ``ava.agent.Signature(...)``, or another DSPy Signature class. ``runtime``
    defaults to the workflow's ``agent_defaults`` runtime, else PredictRLM.
    ``skills`` are ``ava.agent.Skill`` objects the agent may load when needed.
    ``connections`` are ``ava.Connector`` instances and ``ava.MCP`` servers; a
    Connector's tools reach the agent as ``<integration>__<tool>``.
    ``integrations`` is its older name; give one of the two.
    ``allow_failure`` offers the agent a ``fail_step(reason)`` tool: calling it
    fails the step with ``AgentCouldNotFinishError``, without retry.
    """
    _reject_nested_agent_decorator()
    if signature is None:
        raise TypeError("ava.agent_step requires a Signature as its first argument")
    if evaluations is not None and not isinstance(evaluations, Evaluations):
        raise TypeError("ava.agent_step evaluations must be an ava.Evaluations declaration")
    step_runtime, step_tools, step_skills = _step_configuration(
        owner="ava.agent_step", runtime=runtime, tools=tools, skills=skills, removed=removed
    )
    declared = step_integrations(
        "ava.agent_step", integrations, agent=True, tools=step_tools, connections=connections
    )

    def decorator(user_fn: Callable[..., Any]) -> Node:
        _reject_nested_agent_decorator()
        public_signature = _public_step_signature(user_fn, decoration_namespace())
        step_interface = step_interface_from_signature(public_signature)
        spec = _AgentStepSpec(
            user_fn.__name__,
            signature=signature,
            runtime=step_runtime,
            tools=step_tools,
            skills=step_skills,
            public_signature=public_signature,
            evaluations=evaluations,
            integrations=declared,
            allow_failure=allow_failure,
        )

        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            # Resolve process-local capture state only after reaching the worker.
            from avalanche.evaluation_capture import capture_step_evaluations

            with (
                capture_step_evaluations(spec.evaluations, step_name=spec.step_name),
                bound_integrations(spec.step_name, spec.integrations) as accounts,
            ):
                async with spec.integration_tools(accounts) as integration_tools:
                    agent = spec.make_agent(integration_tools)
                    result = user_fn(*args, **kwargs, agent=agent)
                    value = await result if inspect.isawaitable(result) else result
            if not agent.called:
                _logger.warning(
                    "agent step %r finished without calling its agent: no model ran, so "
                    "no trace or evaluation was recorded. Call the agent once, or make "
                    "this a plain ava.step.",
                    spec.step_name,
                )
            return value

        update_wrapper(wrapper, user_fn)
        wrapper.__signature__ = spec.public_signature  # type: ignore[attr-defined]
        wrapper.__agent_step__ = spec  # type: ignore[attr-defined]
        return Node(
            wrapper,
            NodeType.STEP,
            num_returns=1,
            policy=StepPolicy(retries=retries, on_uncertain=on_uncertain),
            step_interface=step_interface,
            integrations=declared,
        )

    return decorator


class _InlineAgentFuture(NodeFuture):
    def __call__(self, user_fn: Callable[..., Any]) -> Never:
        raise AgentStepError(
            "ava.agent.step(...) inside a workflow returns an inline node future, "
            "not a decorator. Declare bodyful agent decorators outside the workflow."
        )


class _InlineAgentNode(Node):
    # One signature field is one value, even when that value is a collection.
    _expand_single_return = False

    def _make_future(
        self,
        *,
        future_id: str,
        node_slug: str,
        graph_ref: DefaultDict[str, list[str]],
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> NodeFuture:
        return _InlineAgentFuture(
            node=self,
            future_id=future_id,
            node_slug=node_slug,
            graph_ref=graph_ref,
            args=args,
            kwargs=kwargs,
        )


def _step(
    signature: type[dspy.Signature],
    *,
    inputs: Mapping[str, Any] | None = None,
    slug: str | None = None,
    runtime: AgentRuntime | None = None,
    tools: Sequence[Callable[..., Any]] = (),
    skills: Sequence[Skill] = (),
    connections: Sequence[Integration] = NOT_GIVEN,
    integrations: Sequence[Integration] = NOT_GIVEN,
    evaluations: Evaluations[InputT, OutputT] | None = None,
    retries: int = 7,
    on_uncertain: UncertaintyPolicy = "retry",
    allow_failure: bool = True,
    **removed: object,
) -> NodeFuture | Callable[[Callable[..., Any]], Node]:
    """Invoke an inline agent in a workflow, or declare a bodyful agent outside it."""
    if _workflow_context.get() is None:
        if inputs is not None or slug is not None:
            raise TypeError("ava.agent.step inputs= and slug= require a workflow body")
        return agent_step(
            signature,
            runtime=runtime,
            tools=tools,
            skills=skills,
            connections=connections,
            integrations=integrations,
            evaluations=evaluations,
            retries=retries,
            on_uncertain=on_uncertain,
            allow_failure=allow_failure,
            **removed,
        )

    if evaluations is not None and not isinstance(evaluations, Evaluations):
        raise TypeError("ava.agent.step evaluations must be an ava.Evaluations declaration")
    signature = resolve_signature(signature, name="inline agent")
    if inputs is not None:
        if not isinstance(inputs, Mapping):
            raise TypeError("ava.agent.step inputs must be a mapping")
        unexpected = [name for name in inputs if name not in signature.input_fields]
        if unexpected:
            raise AgentStepError(f"inline agent has unexpected input fields {unexpected}")
    node = _inline_agent_node(
        signature, slug, runtime, tools, skills, evaluations, removed,
        StepPolicy(retries=retries, on_uncertain=on_uncertain),
        connections,
        integrations,
        allow_failure,
    )
    return node(**inputs) if inputs is not None else node()


def _inline_agent_node(
    signature: type[dspy.Signature],
    slug: str | None,
    runtime: AgentRuntime | None,
    tools: Sequence[Callable],
    skills: Sequence[Skill],
    evaluations: Evaluations[InputT, OutputT] | None,
    removed: Mapping[str, object],
    policy: StepPolicy,
    connections: object,
    integrations: object,
    allow_failure: bool = True,
    notice: bool = True,
) -> _InlineAgentNode:
    step_runtime, step_tools, step_skills = _step_configuration(
        owner="ava.agent.step", runtime=runtime, tools=tools, skills=skills, removed=removed
    )
    declared = step_integrations(
        "ava.agent.step",
        integrations,
        agent=True,
        tools=step_tools,
        connections=connections,
        notice=notice,
    )
    output_fields = signature.output_fields
    output_names = tuple(output_fields)
    output_annotations = tuple(field.rebuild_annotation() for field in output_fields.values())
    public_signature = inspect.Signature(
        parameters=[
            inspect.Parameter(
                name,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                annotation=field.rebuild_annotation(),
            )
            for name, field in signature.input_fields.items()
        ],
        return_annotation=(
            output_annotations[0] if len(output_annotations) == 1 else tuple[output_annotations]
        ),
    )
    spec = _AgentStepSpec(
        signature.__name__,
        signature=signature,
        runtime=step_runtime,
        tools=step_tools,
        skills=step_skills,
        public_signature=public_signature,
        evaluations=evaluations,
        integrations=declared,
        allow_failure=allow_failure,
    )

    async def invoke(*args: Any, **kwargs: Any) -> Any:
        from avalanche.evaluation_capture import capture_step_evaluations

        with (
            capture_step_evaluations(spec.evaluations, step_name=spec.step_name),
            bound_integrations(spec.step_name, spec.integrations) as accounts,
        ):
            bound = public_signature.bind(*args, **kwargs)
            async with spec.integration_tools(accounts) as integration_tools:
                result = await spec.make_agent(integration_tools)(**bound.arguments)
            values = tuple(getattr(result.outputs, name) for name in output_names)
            return values[0] if len(values) == 1 else values

    invoke.__name__ = spec.step_name
    invoke.__qualname__ = spec.step_name
    invoke.__doc__ = signature.instructions
    invoke.__signature__ = public_signature  # type: ignore[attr-defined]
    invoke.__agent_step__ = spec  # type: ignore[attr-defined]
    node = _InlineAgentNode(
        invoke,
        NodeType.STEP,
        num_returns=len(output_fields),
        policy=policy,
        slug=slug,
        step_interface=step_interface_from_signature(public_signature),
        integrations=declared,
    )
    return node


class _StepFactory:
    __call__ = staticmethod(_step)

    def map[T, B, I, O](
        self,
        signature: type[dspy.Signature],
        *mapped: list[T] | NodeFuture | InputRef,
        max_items: int | None = None,
        fail_fast: bool = True,
        max_parallel: int | None = None,
        labels: Sequence[str] | None = None,
        slug: str | None = None,
        runtime: AgentRuntime | None = None,
        tools: Sequence[Callable[..., B]] = (),
        skills: Sequence[Skill] = (),
        connections: Sequence[Integration] | B = NOT_GIVEN,
        integrations: Sequence[Integration] = NOT_GIVEN,
        evaluations: Evaluations[I, O] | None = None,
        retries: int = 7,
        on_uncertain: UncertaintyPolicy = "retry",
        allow_failure: bool = True,
        **broadcast: B,
    ) -> MapFuture:
        """Map signature input fields positionally; remaining fields are broadcast."""
        signature = resolve_signature(signature, name="inline agent map")
        own_field = "connections" in signature.input_fields
        if connections is not NOT_GIVEN and own_field:
            # The signature's own field: broadcast like any other. Such a step
            # lists its connections with integrations=.
            broadcast["connections"] = connections
            connections = NOT_GIVEN
        node = _inline_agent_node(
            signature, slug, runtime, tools, skills, evaluations, {},
            StepPolicy(retries=retries, on_uncertain=on_uncertain),
            connections,
            integrations,
            allow_failure,
            notice=not own_field,
        )
        return node.map(
            *mapped, max_items=max_items, fail_fast=fail_fast,
            max_parallel=max_parallel, labels=labels, **broadcast,
        )


step = _StepFactory()


def _public_step_signature(
    user_fn: Callable[..., Any], localns: dict[str, object] | None
) -> inspect.Signature:
    signature = resolve_step_signature(user_fn, localns)
    agent_parameter = signature.parameters.get("agent")
    if agent_parameter is None:
        raise AgentStepError(
            f"agent step {user_fn.__qualname__!r} requires a keyword-only agent parameter"
        )
    if agent_parameter.kind is not inspect.Parameter.KEYWORD_ONLY:
        raise AgentStepError(
            f"agent step {user_fn.__qualname__!r} agent parameter must be keyword-only"
        )
    if agent_parameter.default is not inspect.Parameter.empty:
        raise AgentStepError(
            f"agent step {user_fn.__qualname__!r} agent parameter is framework-injected "
            "and cannot have a default"
        )

    if agent_parameter.annotation is not Agent:
        raise AgentStepError(
            f"agent step {user_fn.__qualname__!r} agent parameter must be annotated ava.Agent"
        )

    parameters = [
        parameter for name, parameter in signature.parameters.items() if name != "agent"
    ]
    return signature.replace(parameters=parameters)


def _describe_signature(dspy_signature: type[dspy.Signature]) -> str:
    inputs = ", ".join(dspy_signature.input_fields)
    outputs = ", ".join(dspy_signature.output_fields)
    return f"signature {dspy_signature.__name__}({inputs}) -> ({outputs})"
