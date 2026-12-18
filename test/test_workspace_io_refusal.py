"""ava.Workspace never crosses a step boundary: not by annotation, alias, field or value."""

import dataclasses
import typing
from pathlib import Path

import pytest

import avalanche as ava
from avalanche.workspace import (
    NOT_AN_IO_TYPE,
    refuse_workspace_annotation,
    refuse_workspace_value,
)

type Shared = ava.Workspace
type SharedList = list[ava.Workspace]


@dataclasses.dataclass
class Bundle:
    name: str
    memory: ava.Workspace


@dataclasses.dataclass
class GenericBundle[T]:
    item: T
    shared: ava.Workspace


class Model(typing.TypedDict):
    notes: list[Bundle]


@pytest.mark.parametrize(
    "annotation", [Shared, SharedList, Bundle, list[Bundle], Model, GenericBundle[int]]
)
def test_aliased_and_nested_workspace_annotations_are_refused(annotation):
    with pytest.raises(TypeError, match="not an input/output type"):
        refuse_workspace_annotation(annotation, "step 'x' parameter")


def test_a_step_declared_with_an_aliased_workspace_is_refused():
    with pytest.raises(TypeError, match="not an input/output type"):

        @ava.step
        def uses(memory: Shared) -> int:
            return 1


def test_directory_annotations_still_pass():
    refuse_workspace_annotation(list[ava.Directory] | None, "ok")


def _loaded() -> ava.Workspace:
    handle = object.__new__(ava.Workspace)
    return handle


@pytest.mark.parametrize(
    "value",
    [
        lambda w: w,
        lambda w: {"memory": w},
        lambda w: [1, (w,)],
        lambda w: Bundle(name="n", memory=w),
    ],
)
def test_a_loaded_workspace_value_is_refused_at_the_boundary(value):
    with pytest.raises(TypeError) as refused:
        refuse_workspace_value(value(_loaded()), "step 'remember' result")
    assert NOT_AN_IO_TYPE in str(refused.value)


def test_plain_values_pass_the_boundary(tmp_path: Path):
    refuse_workspace_value({"a": [1, "x", tmp_path.name], "b": None}, "ok")


def test_a_step_taking_a_specialized_generic_holding_a_workspace_is_refused():
    with pytest.raises(TypeError, match="not an input/output type"):

        @ava.step
        def uses(bundle: GenericBundle[int]) -> int:
            return 1


def test_a_refused_result_publishes_nothing(tmp_path, monkeypatch):
    from avalanche.local_workspaces import LocalWorkspaceStore

    monkeypatch.setenv("AVALANCHE_LOCAL_WORKSPACE_ROOT", str(tmp_path))

    @ava.source(retries=0)
    def leak():
        memory = ava.Workspace.load("boundary-probe", create=True)
        (memory.path / "should-not-publish.txt").write_text("x")
        return memory

    @ava.workflow
    def flow():
        return leak()

    with pytest.raises(Exception, match="not an input/output type"):
        flow().run(executor=ava.LocalExecutor()).result()
    store = LocalWorkspaceStore()
    head = store.head("boundary-probe")
    assert head is None or not list(store.files("boundary-probe", head))
