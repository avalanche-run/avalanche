"""FastAPI JSON routes backed by the operator's existing unary RPCs."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable, Coroutine, Mapping
from http import HTTPStatus
from typing import Annotated, Literal
from urllib.parse import unquote
from uuid import uuid4

import grpc
from fastapi import APIRouter, Body, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from google.protobuf.json_format import MessageToJson, ParseDict, ParseError
from google.protobuf.message import Message
from pydantic import BaseModel, ConfigDict, Field, JsonValue, TypeAdapter, ValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import ClientDisconnect
from starlette.routing import Match
from starlette.types import Scope

from avalanche.results import EncodedWorkflowResult, RunResult
from avalanche.run_status import HumanStatus
from avalanche.workspace import WorkspaceNotFound

from .models import ScheduleInput
from .proto import operator_pb2 as pb
from .proto import operator_pb2_grpc as pb_grpc
from .workspace_routes import create_workspace_router

_MAX_BODY_BYTES = 4 * 1024 * 1024
_RPC_TIMEOUT_SECONDS = 30.0
# Finding the flows of a project imports its code, which may take its own 30 seconds.
_PREVIEW_TIMEOUT_SECONDS = 90.0
_JSON_OBJECT = TypeAdapter(dict[str, JsonValue])
_RESPONSE_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    # A rejected request or bodyless mutation can leave unread bytes behind.
    "Connection": "close",
}
_HTTP_ERRORS = {
    grpc.StatusCode.INVALID_ARGUMENT: HTTPStatus.BAD_REQUEST,
    grpc.StatusCode.NOT_FOUND: HTTPStatus.NOT_FOUND,
    grpc.StatusCode.ALREADY_EXISTS: HTTPStatus.CONFLICT,
    grpc.StatusCode.FAILED_PRECONDITION: HTTPStatus.CONFLICT,
    grpc.StatusCode.ABORTED: HTTPStatus.CONFLICT,
    grpc.StatusCode.OUT_OF_RANGE: HTTPStatus.BAD_REQUEST,
    grpc.StatusCode.UNAUTHENTICATED: HTTPStatus.UNAUTHORIZED,
    grpc.StatusCode.PERMISSION_DENIED: HTTPStatus.FORBIDDEN,
    grpc.StatusCode.RESOURCE_EXHAUSTED: HTTPStatus.TOO_MANY_REQUESTS,
    grpc.StatusCode.UNAVAILABLE: HTTPStatus.SERVICE_UNAVAILABLE,
    grpc.StatusCode.DEADLINE_EXCEEDED: HTTPStatus.GATEWAY_TIMEOUT,
    grpc.StatusCode.UNIMPLEMENTED: HTTPStatus.NOT_IMPLEMENTED,
}


class _CreateRun(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

    workflow_selector: str = Field(
        min_length=1,
        description="Workflow ID (file.py::name) or flow name (price-orders) to execute.",
    )
    project: str = Field(
        default="",
        description="Project of the flow, when flows of several projects have that name.",
    )
    run_id: str = Field(
        default_factory=lambda: f"run_{uuid4().hex}",
        min_length=1,
        description="Idempotency key; generated when omitted.",
    )
    input_json: dict[str, JsonValue] = Field(default_factory=dict)
    context_json: dict[str, JsonValue] = Field(default_factory=dict)


class _DecisionSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    outcome: dict[str, JsonValue]


class _SetSchedule(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

    enabled: bool = Field(description="True enables the cron schedule; false disables it.")
    input_json: ScheduleInput | None = Field(
        default=None,
        description=(
            "Input for future cron runs, only when enabling; omitted keeps the stored input."
        ),
    )


class _Query(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _WaitQuery(_Query):
    offset: int = Field(default=0, ge=0, le=2**32 - 1)
    limit: int = Field(default=64, ge=1, le=64)


class _PageQuery(_Query):
    page_size: int = Field(default=100, ge=1, le=2**32 - 1)
    continuation: str | None = Field(
        default=None,
        description="JSON-encoded next_page reference from the preceding response, unchanged.",
    )

    def continuation_message(self) -> pb.ContinuationRefV2 | None:
        if self.continuation is None:
            return None
        value = _JSON_OBJECT.validate_json(self.continuation, strict=True)
        return ParseDict(value, pb.ContinuationRefV2())


class _ResultQuery(_Query):
    entry: int | None = Field(default=None, ge=1)
    node_id: str | None = Field(default=None, min_length=1)
    # Reaction run M of the state entry; needs entry.
    reaction: int | None = Field(default=None, ge=1)
    # The state entry's exit hook run; needs entry, not with reaction.
    exit: bool = False


class _FlowsQuery(_PageQuery):
    project: str = Field(default="", description="Only the flows of this project.")


class _RunsQuery(_PageQuery):
    workflow_selector: str = ""
    project: str = Field(default="", description="Only the runs of this project.")
    status: HumanStatus | None = Field(
        default=None, description="Only the runs with this status."
    )


class _ActivityQuery(_PageQuery):
    node_id: str = ""
    order: Literal["forward", "newest_first"] = "forward"


class _CloudSignInQuery(_Query):
    wait_seconds: float = Field(default=0.0, ge=0.0, le=20.0)


class _CloudDeployQuery(_Query):
    wait_seconds: float = Field(default=0.0, ge=0.0, le=20.0)


class _CloudDeploymentQuery(_Query):
    project: str = Field(min_length=1, description="The local project, as named on its flows.")


class _DeployCloudProject(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    project: str = Field(min_length=1, description="The local project, as named on its flows.")


class _LinkCloudProject(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    project: str = Field(min_length=1, description="The local project, as named on its flows.")
    cloud_project_id: str | None = Field(
        default=None,
        min_length=1,
        description="The cloud project; omitted creates one with the local project's name.",
    )


class _EvaluationsQuery(_Query):
    node_id: str = ""


class _ErrorDetail(BaseModel):
    code: str
    message: str


class _ErrorResponse(BaseModel):
    error: _ErrorDetail


def _body_length(request: Request, *, required: bool) -> int | None:
    # Cross-origin JSON mutations require a preflight; ordinary forms do not.
    media_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    if media_type != "application/json":
        raise HTTPException(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "Expected application/json")
    if "transfer-encoding" in request.headers:
        raise HTTPException(HTTPStatus.BAD_REQUEST, "Transfer-Encoding is not supported")
    lengths = request.headers.getlist("content-length")
    if not lengths:
        if required:
            raise HTTPException(HTTPStatus.LENGTH_REQUIRED, "Content-Length is required")
        return None
    if len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdigit():
        raise HTTPException(HTTPStatus.BAD_REQUEST, "Invalid Content-Length")
    length = int(lengths[0])
    if length > _MAX_BODY_BYTES:
        raise HTTPException(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "Request body exceeds 4 MiB")
    return length


class _BoundedRequest(Request):
    def __init__(self, request: Request, length: int) -> None:
        super().__init__(request.scope, request.receive)
        self._length = length

    async def stream(self) -> AsyncIterator[bytes]:
        received = 0
        try:
            async for chunk in super().stream():
                received += len(chunk)
                if received > self._length:
                    raise HTTPException(HTTPStatus.BAD_REQUEST, "Body exceeds Content-Length")
                yield chunk
        except ClientDisconnect as exc:
            raise HTTPException(HTTPStatus.BAD_REQUEST, "Incomplete request body") from exc
        if received != self._length:
            raise HTTPException(HTTPStatus.BAD_REQUEST, "Incomplete request body")


class _RestRoute(APIRoute):
    def matches(self, scope: Scope) -> tuple[Match, Scope]:
        if scope["type"] != "http":
            return super().matches(scope)
        # Match URL segments before decoding so an escaped slash inside a run ID
        # cannot become a route separator. Decode the captured identifier once.
        match, child = super().matches({**scope, "path": scope["raw_path"].decode("latin-1")})
        if match != Match.NONE:
            child["path_params"] = {
                name: unquote(value) for name, value in child["path_params"].items()
            }
        return match, child

    def get_route_handler(self) -> Callable[[Request], Coroutine[None, None, Response]]:
        handler = super().get_route_handler()

        async def guarded(request: Request) -> Response:
            # Keep duplicate detection separate from Pydantic's single-value query extraction.
            query = request.query_params.multi_items()
            if len(query) > 16:
                raise ValueError("Max number of fields exceeded")
            if len({key for key, _ in query}) != len(query):
                raise HTTPException(HTTPStatus.BAD_REQUEST, "Duplicate query parameter")
            if request.method == "POST":
                length = _body_length(request, required=self.body_field is not None)
                if length is not None:
                    request = _BoundedRequest(request, length)
            return await handler(request)

        return guarded


def _protobuf_response(message: Message, status: HTTPStatus = HTTPStatus.OK) -> Response:
    return Response(
        MessageToJson(
            message,
            preserving_proto_field_name=True,
            always_print_fields_with_no_presence=True,
        ),
        status_code=status,
        media_type="application/json",
        headers=_RESPONSE_HEADERS,
    )


def _error_response(
    status: int, code: str, message: str, headers: Mapping[str, str] | None = None
) -> JSONResponse:
    return JSONResponse(
        {"error": {"code": code, "message": message}},
        status_code=status,
        headers={**_RESPONSE_HEADERS, **(headers or {})},
    )


def _request_error(error: Mapping[str, object]) -> str:
    """One request validation error as "<where> <field>: <reason>", e.g. a missing header."""
    where, *field = error["loc"]
    if where == "header":
        field = [str(name).title() for name in field]
    name = ".".join(str(part) for part in field)
    return f"{where} {name}: {error['msg']}" if name else f"{where}: {error['msg']}"


def create_rest_app(channel: grpc.Channel) -> FastAPI:
    """Build the /api subapplication; the browser listener owns the gRPC channel."""
    app = FastAPI(
        title="Avalanche operator REST API",
        version="1",
        description=(
            "Local operator control backed by the gRPC API. Responses use protobuf JSON: "
            "field names are snake_case and 64-bit integers are decimal strings."
        ),
        redirect_slashes=False,
        redoc_url=None,
    )
    router = APIRouter(
        route_class=_RestRoute,
        responses={
            400: {"model": _ErrorResponse, "description": "Invalid request"},
            "default": {"model": _ErrorResponse, "description": "HTTP or operator error"},
        },
    )
    stub = pb_grpc.OperatorServiceV2Stub(channel)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        status = HTTPStatus(exc.status_code)
        if not isinstance(exc.detail, str):
            raise TypeError("HTTP error details must be text")
        message = exc.detail
        headers = dict(exc.headers or {})
        if status == HTTPStatus.NOT_FOUND:
            message = "Unknown API route"
        elif status == HTTPStatus.METHOD_NOT_ALLOWED:
            message = "Method not allowed"
            # Starlette reports the first matching route, not every method for its path.
            allowed: set[str] = set()
            for route in router.routes:
                if (
                    isinstance(route, APIRoute)
                    and route.matches(request.scope)[0] == Match.PARTIAL
                ):
                    allowed.update(route.methods)
            if allowed:
                headers["Allow"] = ", ".join(sorted(allowed))
        return _error_response(status, status.name, message, headers)

    @app.exception_handler(RequestValidationError)
    @app.exception_handler(ValidationError)
    @app.exception_handler(ParseError)
    @app.exception_handler(ValueError)
    async def invalid_request(
        request: Request,
        exc: RequestValidationError | ValidationError | ParseError | ValueError,
    ) -> JSONResponse:
        if isinstance(exc, RequestValidationError):
            # str() of this error names the endpoint's source file and line.
            message = "; ".join(_request_error(error) for error in exc.errors())
        else:
            message = str(exc)
        return _error_response(HTTPStatus.BAD_REQUEST, "INVALID_ARGUMENT", message)

    @app.exception_handler(WorkspaceNotFound)
    async def workspace_not_found(request: Request, exc: WorkspaceNotFound) -> JSONResponse:
        return _error_response(HTTPStatus.NOT_FOUND, "NOT_FOUND", str(exc))

    @app.exception_handler(grpc.RpcError)
    async def rpc_error(request: Request, exc: grpc.RpcError) -> JSONResponse:
        code = exc.code()
        status = _HTTP_ERRORS.get(code, HTTPStatus.INTERNAL_SERVER_ERROR)
        return _error_response(status, code.name, exc.details())

    @router.get("/v1/flows", summary="Discover workflows")
    def discover_flows(query: Annotated[_FlowsQuery, Query()]) -> Response:
        return _protobuf_response(
            stub.DiscoverFlows(
                pb.DiscoverFlowsRequestV2(
                    page_size=query.page_size,
                    continuation=query.continuation_message(),
                    project=query.project or None,
                ),
                timeout=_RPC_TIMEOUT_SECONDS,
            )
        )

    @router.post(
        "/v1/flows/{workflow_selector}/schedule",
        summary="Enable or disable a workflow's cron schedule",
        description=(
            "Schedules start disabled. The operator stores the state: it survives "
            "rediscovery, source reload and operator restarts."
        ),
    )
    def set_schedule(
        workflow_selector: str, payload: _SetSchedule, query: Annotated[_Query, Query()]
    ) -> Response:
        return _protobuf_response(
            stub.SetScheduleEnabled(
                pb.SetScheduleEnabledRequestV2(
                    workflow_selector=workflow_selector,
                    enabled=payload.enabled,
                    input_json=(
                        None
                        if payload.input_json is None
                        else json.dumps(payload.input_json, allow_nan=False)
                    ),
                ),
                timeout=_RPC_TIMEOUT_SECONDS,
            )
        )

    @router.get("/v1/runs", summary="List run summaries")
    def list_runs(query: Annotated[_RunsQuery, Query()]) -> Response:
        return _protobuf_response(
            stub.ListRunSummaries(
                pb.ListRunSummariesRequestV2(
                    workflow_selector=query.workflow_selector,
                    page_size=query.page_size,
                    continuation=query.continuation_message(),
                    project=query.project or None,
                    status=query.status,
                    resumable=True,
                ),
                timeout=_RPC_TIMEOUT_SECONDS,
            )
        )

    @router.post("/v1/runs", status_code=HTTPStatus.ACCEPTED, summary="Start a workflow run")
    def create_run(payload: _CreateRun, query: Annotated[_Query, Query()]) -> Response:
        return _protobuf_response(
            stub.StartRun(
                pb.StartRunRequestV2(
                    run_id=payload.run_id,
                    workflow_selector=payload.workflow_selector,
                    input_json=json.dumps(payload.input_json, allow_nan=False),
                    context_json=json.dumps(payload.context_json, allow_nan=False),
                    project=payload.project or None,
                ),
                timeout=_RPC_TIMEOUT_SECONDS,
            ),
            HTTPStatus.ACCEPTED,
        )

    @router.get("/v1/runs:resolve", summary="Resolve a typed flow or machine key")
    def resolve_run(workflow_selector: str, key_fields: str) -> Response:
        return _protobuf_response(
            stub.ResolveRun(
                pb.ResolveRunRequestV2(
                    workflow_selector=workflow_selector, key_fields_json=key_fields
                ),
                timeout=_RPC_TIMEOUT_SECONDS,
            )
        )

    @router.get("/v1/runs/{run_id}", summary="Get a run snapshot")
    def get_run(run_id: str, query: Annotated[_Query, Query()]) -> Response:
        return _protobuf_response(
            stub.GetRunSnapshot(
                pb.GetRunSnapshotRequestV2(run_id=run_id), timeout=_RPC_TIMEOUT_SECONDS
            )
        )

    @router.post("/v1/runs/{run_id}/cancel", summary="Cancel a workflow run")
    def cancel_run(run_id: str, query: Annotated[_Query, Query()]) -> Response:
        return _protobuf_response(
            stub.CancelRun(pb.CancelRunRequestV2(run_id=run_id), timeout=_RPC_TIMEOUT_SECONDS)
        )

    def control_wait(request: pb.ControlWaitRequestV2) -> Response:
        try:
            return _protobuf_response(stub.ControlWait(request, timeout=_RPC_TIMEOUT_SECONDS))
        except grpc.RpcError as exc:
            if exc.code() == grpc.StatusCode.INVALID_ARGUMENT:
                raise HTTPException(422, "invalid_wait_submission") from exc
            raise

    @router.get("/v1/runs/{run_id}/links", summary="Read native child and parent links")
    def run_links(run_id: str, query: Annotated[_Query, Query()]) -> Response:
        from .machine_control import MachineControlRequest

        response = stub.ControlMachine(
            pb.ControlMachineRequestV2(
                request_json=(
                    MachineControlRequest(op="links", run_id=run_id).model_dump_json()
                )
            ),
            timeout=_RPC_TIMEOUT_SECONDS,
        )
        return JSONResponse(json.loads(response.result_json))

    @router.get("/v1/runs/{run_id}/waits", summary="List pinned wait cards")
    def list_waits(run_id: str, query: Annotated[_WaitQuery, Query()]) -> Response:
        return control_wait(
            pb.ControlWaitRequestV2(
                run_id=run_id, kind="list", offset=query.offset, limit=query.limit
            )
        )

    @router.post("/v1/runs/{run_id}/events/{key}", summary="Send one exact declared event")
    def send_event(
        run_id: str,
        key: str,
        payload: dict[str, JsonValue],
        idempotency_key: Annotated[str, Header(min_length=1)],
        query: Annotated[_Query, Query()],
    ) -> Response:
        return control_wait(
            pb.ControlWaitRequestV2(
                run_id=run_id,
                kind="event",
                address=key,
                payload_json=json.dumps(payload, allow_nan=False),
                idempotency_key=idempotency_key,
            )
        )

    @router.post("/v1/runs/{run_id}/decisions/{node}", summary="Submit a typed decision")
    def decide(
        run_id: str,
        node: str,
        payload: _DecisionSubmission,
        idempotency_key: Annotated[str, Header(min_length=1)],
        query: Annotated[_Query, Query()],
    ) -> Response:
        return control_wait(
            pb.ControlWaitRequestV2(
                run_id=run_id,
                kind="decision",
                address=node,
                payload_json=json.dumps(payload.outcome, allow_nan=False),
                idempotency_key=idempotency_key,
            )
        )

    @router.get(
        "/v1/runs/{run_id}/result",
        response_model=RunResult,
        summary="Read a run, state entry, reaction run, exit hook run or step result",
    )
    def get_result(run_id: str, query: Annotated[_ResultQuery, Query()]):
        if query.reaction is not None and query.entry is None:
            raise HTTPException(422, "reaction_needs_entry")
        if query.exit and query.entry is None:
            raise HTTPException(422, "exit_needs_entry")
        if query.exit and query.reaction is not None:
            raise HTTPException(422, "exit_or_reaction")
        response = stub.GetRunResult(
            pb.GetRunResultRequestV2(
                run_id=run_id,
                entry=query.entry,
                node_id=query.node_id,
                reaction=query.reaction,
                exit=query.exit or None,
            ),
            timeout=_RPC_TIMEOUT_SECONDS,
        )
        return RunResult.from_payload(
            run_id,
            EncodedWorkflowResult(value_json=response.value.value_json),
            entry=query.entry,
            node_id=query.node_id,
            reaction=query.reaction,
            exit=query.exit or None,
        )

    @router.get("/v1/runs/{run_id}/output", summary="Get a completed run's output")
    def get_output(run_id: str, query: Annotated[_Query, Query()]) -> Response:
        return _protobuf_response(
            stub.GetRunResult(
                pb.GetRunResultRequestV2(run_id=run_id), timeout=_RPC_TIMEOUT_SECONDS
            )
        )

    @router.get("/v1/runs/{run_id}/activity", summary="List run activity")
    def list_activity(run_id: str, query: Annotated[_ActivityQuery, Query()]) -> Response:
        return _protobuf_response(
            stub.ListRunActivity(
                pb.ListRunActivityRequestV2(
                    run_id=run_id,
                    page_size=query.page_size,
                    continuation=query.continuation_message(),
                    node_id=query.node_id,
                    order=(
                        pb.PAGE_ORDER_V2_NEWEST_FIRST
                        if query.order == "newest_first"
                        else pb.PAGE_ORDER_V2_FORWARD
                    ),
                ),
                timeout=_RPC_TIMEOUT_SECONDS,
            )
        )

    @router.get("/v1/runs/{run_id}/evaluations", summary="List run evaluations")
    def list_evaluations(run_id: str, query: Annotated[_EvaluationsQuery, Query()]) -> Response:
        return _protobuf_response(
            stub.ListEvaluations(
                pb.ListEvaluationsRequestV2(run_id=run_id, node_id=query.node_id),
                timeout=_RPC_TIMEOUT_SECONDS,
            )
        )

    def machine_control(**values) -> JsonValue:
        from .machine_control import MachineControlRequest

        request = MachineControlRequest(**values)
        try:
            response = stub.ControlMachine(
                pb.ControlMachineRequestV2(request_json=request.model_dump_json()),
                timeout=_RPC_TIMEOUT_SECONDS,
            )
        except grpc.RpcError as exc:
            if exc.code() == grpc.StatusCode.INVALID_ARGUMENT:
                raise HTTPException(422, exc.details()) from exc
            raise
        return json.loads(response.result_json)

    @router.get("/v1/runs/{run_id}/machine")
    def get_machine(run_id: str) -> JsonValue:
        return machine_control(op="get", run_id=run_id)

    @router.post("/v1/runs/{run_id}/machine/events/{name}", status_code=202)
    def send_machine_event(
        run_id: str,
        name: str,
        payload: Annotated[JsonValue, Body()],
        idempotency_key: Annotated[str, Header(min_length=1, max_length=256)],
    ) -> JsonValue:
        return machine_control(
            op="send",
            run_id=run_id,
            event=name,
            payload=payload,
            idempotency_key=idempotency_key,
        )

    @router.get("/v1/runs/{run_id}/machine/history")
    def machine_history(run_id: str, cursor: str | None = None, limit: int = 20) -> JsonValue:
        return machine_control(op="history", run_id=run_id, cursor=cursor, limit=limit)

    @router.get("/v1/runs/{run_id}/machine/entries/{entry}")
    def machine_state_entry(run_id: str, entry: int) -> JsonValue:
        return machine_control(op="entry", run_id=run_id, entry=entry)

    @router.get("/v1/runs/{run_id}/machine/entries/{entry}/events")
    def machine_state_entry_events(
        run_id: str, entry: int, cursor: str | None = None, limit: int = 20
    ) -> JsonValue:
        return machine_control(
            op="events", run_id=run_id, entry=entry, cursor=cursor, limit=limit
        )

    @router.get("/v1/runs/{run_id}/machine/entries/{entry}/reactions")
    def machine_reaction_runs(
        run_id: str, entry: int, cursor: str | None = None, limit: int = 20
    ) -> JsonValue:
        return machine_control(
            op="reactions", run_id=run_id, entry=entry, cursor=cursor, limit=limit
        )

    @router.get("/v1/runs/{run_id}/machine/entries/{entry}/reactions/{reaction}")
    def machine_reaction_run(run_id: str, entry: int, reaction: int) -> JsonValue:
        return machine_control(op="reaction", run_id=run_id, entry=entry, reaction=reaction)

    @router.get("/v1/runs/{run_id}/machine/entries/{entry}/exit")
    def machine_exit_run(run_id: str, entry: int) -> JsonValue:
        return machine_control(op="exit", run_id=run_id, entry=entry)

    @router.post("/v1/runs/{run_id}/machine/entries:retry")
    def retry_machine_state_entry(run_id: str) -> JsonValue:
        return machine_control(op="retry", run_id=run_id)

    @router.post("/v1/runs/{run_id}/machine/retries", status_code=201)
    def retry_machine_from_entry(
        run_id: str, entry: Annotated[int | None, Body(embed=True, ge=1)] = None
    ) -> JsonValue:
        # A failed or cancelled run: a new run of its key at the entry's state.
        return machine_control(op="retry_from", run_id=run_id, from_entry=entry)

    @router.post("/v1/runs/{run_id}/machine/timers:fire-next")
    def fire_machine_timer(run_id: str) -> JsonValue:
        return machine_control(op="fire_next", run_id=run_id)

    # Left out of the published API description until a plug-in fills the slot.
    @router.get("/v1/cloud/account", include_in_schema=False)
    def get_cloud_account(query: Annotated[_Query, Query()]) -> Response:
        return _protobuf_response(
            stub.GetCloudAccount(pb.GetCloudAccountRequestV2(), timeout=_RPC_TIMEOUT_SECONDS)
        )

    @router.post("/v1/cloud/sign-ins", status_code=201, include_in_schema=False)
    def start_cloud_sign_in(query: Annotated[_Query, Query()]) -> Response:
        return _protobuf_response(
            stub.StartCloudSignIn(pb.StartCloudSignInRequestV2(), timeout=_RPC_TIMEOUT_SECONDS),
            HTTPStatus.CREATED,
        )

    @router.get("/v1/cloud/sign-ins/{sign_in_id}", include_in_schema=False)
    def get_cloud_sign_in(
        sign_in_id: str, query: Annotated[_CloudSignInQuery, Query()]
    ) -> Response:
        return _protobuf_response(
            stub.GetCloudSignIn(
                pb.GetCloudSignInRequestV2(
                    sign_in_id=sign_in_id, wait_seconds=query.wait_seconds
                ),
                timeout=_RPC_TIMEOUT_SECONDS,
            )
        )

    @router.post("/v1/cloud/account:sign-out", include_in_schema=False)
    def sign_out_cloud(query: Annotated[_Query, Query()]) -> Response:
        return _protobuf_response(
            stub.SignOutCloud(pb.SignOutCloudRequestV2(), timeout=_RPC_TIMEOUT_SECONDS)
        )

    @router.get("/v1/cloud/projects", include_in_schema=False)
    def list_cloud_projects(query: Annotated[_Query, Query()]) -> Response:
        return _protobuf_response(
            stub.ListCloudProjects(
                pb.ListCloudProjectsRequestV2(), timeout=_RPC_TIMEOUT_SECONDS
            )
        )

    @router.post("/v1/cloud/links", status_code=201, include_in_schema=False)
    def link_cloud_project(
        payload: _LinkCloudProject, query: Annotated[_Query, Query()]
    ) -> Response:
        return _protobuf_response(
            stub.LinkCloudProject(
                pb.LinkCloudProjectRequestV2(
                    project=payload.project, cloud_project_id=payload.cloud_project_id
                ),
                timeout=_RPC_TIMEOUT_SECONDS,
            ),
            HTTPStatus.CREATED,
        )

    @router.get("/v1/cloud/links", include_in_schema=False)
    def list_cloud_links(query: Annotated[_Query, Query()]) -> Response:
        return _protobuf_response(
            stub.ListCloudLinks(pb.ListCloudLinksRequestV2(), timeout=_RPC_TIMEOUT_SECONDS)
        )

    @router.post("/v1/cloud/deploys:preview", include_in_schema=False)
    def preview_cloud_deploy(
        payload: _DeployCloudProject, query: Annotated[_Query, Query()]
    ) -> Response:
        return _protobuf_response(
            stub.PreviewCloudDeploy(
                pb.PreviewCloudDeployRequestV2(project=payload.project),
                timeout=_PREVIEW_TIMEOUT_SECONDS,
            )
        )

    @router.post("/v1/cloud/deploys", status_code=201, include_in_schema=False)
    def start_cloud_deploy(
        payload: _DeployCloudProject, query: Annotated[_Query, Query()]
    ) -> Response:
        return _protobuf_response(
            stub.StartCloudDeploy(
                pb.StartCloudDeployRequestV2(project=payload.project),
                timeout=_RPC_TIMEOUT_SECONDS,
            ),
            HTTPStatus.CREATED,
        )

    @router.get("/v1/cloud/deploys/{deploy_id}", include_in_schema=False)
    def get_cloud_deploy(
        deploy_id: str, query: Annotated[_CloudDeployQuery, Query()]
    ) -> Response:
        return _protobuf_response(
            stub.GetCloudDeploy(
                pb.GetCloudDeployRequestV2(
                    deploy_id=deploy_id, wait_seconds=query.wait_seconds
                ),
                timeout=_RPC_TIMEOUT_SECONDS,
            )
        )

    @router.get("/v1/cloud/running-deploy", include_in_schema=False)
    def get_running_cloud_deploy(
        query: Annotated[_CloudDeploymentQuery, Query()],
    ) -> Response:
        return _protobuf_response(
            stub.GetRunningCloudDeploy(
                pb.GetRunningCloudDeployRequestV2(project=query.project),
                timeout=_RPC_TIMEOUT_SECONDS,
            )
        )

    @router.get("/v1/cloud/last-deployment", include_in_schema=False)
    def get_last_cloud_deployment(
        query: Annotated[_CloudDeploymentQuery, Query()],
    ) -> Response:
        return _protobuf_response(
            stub.GetLastCloudDeployment(
                pb.GetLastCloudDeploymentRequestV2(project=query.project),
                timeout=_RPC_TIMEOUT_SECONDS,
            )
        )

    app.include_router(router)
    app.include_router(create_workspace_router())
    return app
