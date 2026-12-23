"""Isolated workflow discovery worker and root identity normalization."""

from __future__ import annotations

import hashlib
import importlib
import json
import logging
import math
import os
import subprocess
import sys
import tempfile
import time
import warnings
from collections import Counter
from collections.abc import Iterable, Iterator
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from typing import Any, TextIO

from croniter import croniter

from avalanche._dataflow import DataflowWorkflow
from avalanche.agent.declaration import AgentDeclaration
from avalanche.classifier.models import ClassifierDeclaration
from avalanche.dag import Workflow
from avalanche.integrations.core import ConnectionNameDeprecationWarning
from avalanche.integrations.declaration import StepIntegrations
from avalanche.machine import MachineDiscoveryWarning
from avalanche.machine_host import MachineOpSpec
from avalanche.mapping import MapSpec
from avalanche.policies import StepPolicy, WaitSpec
from avalanche.run_steps import RunOpSpec

from .models import (
    WorkflowDescriptor,
    WorkflowDiscoveryDiagnostic,
    WorkflowLocator,
    node_display_name,
)
from .project_roots import (
    PROJECT_FILE_NAME,
    FileProject,
    ScanProject,
    launch_folder_projects,
    project_for,
    projects_under,
)
from .project_source import import_source_file, load_project_source
from .source_policy import is_excluded_directory, is_path_in_excluded_directory
from .windows_job import WindowsJob, assign_process, close_job, create_kill_on_close_job
from .workflow_metadata import (
    agent_declarations_for_workflow,
    input_declaration_for_workflow,
    integration_declarations_for_workflow,
    machine_source_code_for_workflow,
    map_specs_for_workflow,
    node_docstring_lines_for_workflow,
    node_source_code_for_workflow,
    step_interface_for_workflow,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ConfiguredRoot:
    alias: str
    path: Path
    target: Path
    project: str
    # Folders below the target that belong to other projects, left out of the scan.
    skipped: tuple[Path, ...] = ()
    # What the IDs of this root's flows start with, before the file.
    id_prefix: str = ""


def project_folder(root: ConfiguredRoot) -> Path:
    """The folder of the project a root belongs to, as its files are now."""
    project = project_for(root.target)
    return root.path if project is None else project.root


@dataclass(frozen=True)
class FileDiscoveryResult:
    """Serializable discovery output and local imports for one candidate file."""

    root_alias: str
    source_path: Path
    descriptors: tuple[WorkflowDescriptor, ...]
    diagnostics: tuple[WorkflowDiscoveryDiagnostic, ...]
    dependencies: tuple[Path, ...]


DEFAULT_DISCOVERY_TIMEOUT = 60.0
# A run imports its flow file again; as long as discovery may take, by default.
DEFAULT_PREPARE_TIMEOUT = DEFAULT_DISCOVERY_TIMEOUT
_DISCOVERY_TERMINATE_GRACE = 1.0


class WorkflowDiscoveryError(RuntimeError):
    """Raised when discovery cannot produce a usable catalog."""

    def __init__(self, diagnostics: tuple[WorkflowDiscoveryDiagnostic, ...]) -> None:
        if not diagnostics:
            raise ValueError("Workflow discovery failure requires a diagnostic")
        self.diagnostics = diagnostics
        super().__init__(
            "; ".join(f"{item.kind} {item.path}: {item.message}" for item in diagnostics)
        )


class WorkflowDiscoveryTimeoutError(WorkflowDiscoveryError):
    """Raised when one discovery worker exceeds its configured deadline."""


def raise_for_discovery_diagnostics(
    diagnostics: tuple[WorkflowDiscoveryDiagnostic, ...],
) -> None:
    """Raise when catalog diagnostics make discovery unusable."""
    failures = tuple(item for item in diagnostics if item.kind not in {"skipped", "warning"})
    if failures:
        raise WorkflowDiscoveryError(failures)


def validate_discovery_timeout(timeout: float) -> None:
    """Raise when a discovery timeout cannot bound one scan."""
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("Discovery timeout must be positive and finite")


def validate_prepare_timeout(timeout: float) -> None:
    """Raise when a prepare timeout cannot bound loading one run's flow file."""
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("Prepare timeout must be positive and finite")


def launch_folder_roots(folder: Path) -> tuple[ConfiguredRoot, ...]:
    """The flow paths of the projects in a folder nobody named to scan; none is fine.

    Only project files count: a flow file outside every project is not started. IDs always
    carry the project, so a project that appears later never changes those of another.
    When the folder itself is the project, they are the ones a start in it gives.
    """
    projects = launch_folder_projects(folder)
    if [project.root for project in projects] == [folder]:
        return configure_roots([str(path) for path in projects[0].file.flow_paths])
    pending = [
        (None, root, target, project)
        for project in projects
        for root, target in _project_targets(project)
    ]
    _refuse_shared_project_names(project for _, _, _, project in pending)
    roots: list[ConfiguredRoot] = []
    for _, root, target, project in pending:
        alias = "-".join((project.name, *root.relative_to(project.root).parts))
        for other in roots:
            if other.alias == alias and other.path != root:
                raise ValueError(
                    f"The flows in {other.path} and {root} would both have IDs that start "
                    f"with {alias!r}. Rename one of the folders, or a project in its "
                    f"{PROJECT_FILE_NAME}."
                )
        roots.append(
            ConfiguredRoot(
                alias=alias,
                path=root,
                target=target,
                project=project.name,
                id_prefix=f"{alias}/",
            )
        )
    return tuple(roots)


def _project_targets(project: FileProject) -> list[tuple[Path, Path]]:
    """The scan root and target of each flow path a project file lists."""
    targets = []
    for flow_path in project.file.flow_paths:
        try:
            target = _existing_target(str(flow_path))
        except ValueError as exc:
            raise ValueError(f"Invalid flows in {project.file.path}: {exc}") from exc
        targets.append((target.parent if target.is_file() else target, target))
    return targets


def _refuse_shared_project_names(projects: Iterable[ScanProject]) -> None:
    named: dict[str, Path] = {}
    for project in projects:
        if named.setdefault(project.name, project.root) != project.root:
            raise ValueError(
                f"Two projects are named {project.name!r}: {named[project.name]} and "
                f"{project.root}. Give each its own name in its {PROJECT_FILE_NAME}."
            )


def configure_roots(paths: list[str]) -> tuple[ConfiguredRoot, ...]:
    """Normalize explicit file/directory inputs, their projects and deterministic aliases.

    Each target belongs to one project: the nearest project file at or above it, else
    the folder itself. A folder that is in no project but holds some gives the flow
    paths of each project below it, and is itself a project for the flows outside them.
    """
    if not paths:
        raise ValueError("At least one workflow target is required")

    pending: list[tuple[str | None, Path, Path, ScanProject]] = []
    skipped: dict[Path, tuple[Path, ...]] = {}
    for value in paths:
        explicit_alias, raw_path = _split_alias(value)
        target = _existing_target(raw_path)
        root = target.parent if target.is_file() else target
        project = project_for(target)
        if project is not None:
            pending.append((explicit_alias, root, target, project))
            continue
        nested, loose = projects_under(target) if target.is_dir() else ((), False)
        if not nested:
            name = explicit_alias or root.name or "root"
            pending.append((explicit_alias, root, target, ScanProject(name=name, root=root)))
            continue
        if explicit_alias is not None:
            raise ValueError(f"An alias cannot name a folder that holds projects: {raw_path}")
        if loose:
            pending.append(
                (None, root, target, ScanProject(name=root.name or "root", root=root))
            )
            skipped[target] = tuple(item.root for item in nested)
        for item in nested:
            pending.extend(
                (None, flow_root, flow_target, item)
                for flow_root, flow_target in _project_targets(item)
            )

    targets = [target for _, _, target, _ in pending]
    if len(set(targets)) != len(targets):
        raise ValueError("Repeated configured workflow target")

    _refuse_shared_project_names(project for _, _, _, project in pending)

    # Files of one folder share its root, so listing one more changes no ID.
    folders = dict.fromkeys((alias, root) for alias, root, _, _ in pending)
    counts = Counter(alias or root.name or "root" for alias, root in folders)
    several_projects = len({project.root for _, _, _, project in pending}) > 1
    roots: list[ConfiguredRoot] = []
    for explicit_alias, root, target, project in pending:
        alias = base_alias = explicit_alias or root.name or "root"
        if counts[base_alias] > 1:
            if explicit_alias is not None:
                raise ValueError(f"Duplicate configured root alias: {base_alias}")
            # Inside a project the path from its folder tells same-named roots apart.
            inside = root.relative_to(project.root).parts
            alias = (
                "-".join((project.name, *inside) if several_projects else inside) or base_alias
            )
        roots.append(
            ConfiguredRoot(
                alias=alias,
                path=root,
                target=target,
                project=project.name,
                skipped=skipped.get(target, ()),
                id_prefix=f"{alias}/" if len(folders) > 1 else "",
            )
        )
    for root in roots:
        if any(other.alias == root.alias and other.path != root.path for other in roots):
            raise ValueError(
                f"Configured root basename {root.path.name!r} is ambiguous; "
                "provide explicit stable aliases"
            )

    return tuple(roots)


def stored_flow_files(
    workflow_id: str,
    roots: tuple[ConfiguredRoot, ...],
    paths: list[str],
    launch_folder: Path | None,
) -> tuple[Path, ...]:
    """Existing files a workflow ID stored by an earlier start may name, likeliest first.

    The ID's file is relative to the folder scanned then, which may since be scanned as
    several roots or through its project file. The file is looked for as an ID of this
    scan, then below each given path and the folder the operator starts in.
    """
    relative_file = workflow_id.rsplit("::", 1)[0]
    files = []
    for root in roots:
        if relative_file.startswith(root.id_prefix):
            files.append(root.path / relative_file.removeprefix(root.id_prefix))
    given = [_existing_target(_split_alias(value)[1]) for value in paths]
    bases = [target.parent if target.is_file() else target for target in given]
    if launch_folder is not None:
        bases.append(launch_folder)
    files.extend(base / relative_file for base in bases)
    return tuple(file for file in files if file.is_file())


def stored_flow_project(
    workflow_id: str,
    roots: tuple[ConfiguredRoot, ...],
    paths: list[str],
    launch_folder: Path | None,
) -> str:
    """The project of a flow known only by the workflow ID an earlier start stored.

    A file that is gone counts where it would lie below the launch folder. Empty when
    no scanned project holds it.
    """
    folders: dict[Path, str] = {}
    for root in roots:
        project = project_for(root.target)
        folders[root.path if project is None else project.root] = root.project

    def owner(file: Path) -> str:
        holding = [folder for folder in folders if file.is_relative_to(folder)]
        return folders[max(holding, key=lambda folder: len(folder.parts))] if holding else ""

    for file in stored_flow_files(workflow_id, roots, paths, launch_folder):
        if project := owner(file):
            return project
    if launch_folder is None:
        return ""
    return owner(launch_folder / workflow_id.rsplit("::", 1)[0])


def _existing_target(raw_path: str) -> Path:
    configured_path = Path(raw_path).expanduser()
    if not configured_path.exists():
        raise ValueError(f"Workflow target does not exist: {raw_path}")
    target = configured_path.resolve()
    if target.is_file():
        if target.suffix != ".py":
            raise ValueError(f"Workflow file target must end in .py: {raw_path}")
        if not os.access(target, os.R_OK):
            raise ValueError(f"Workflow file target is not readable: {raw_path}")
    elif target.is_dir():
        if not os.access(target, os.R_OK | os.X_OK):
            raise ValueError(f"Workflow directory target is not readable: {raw_path}")
    else:
        raise ValueError(f"Workflow target must be a Python file or directory: {raw_path}")
    return target


def discover(
    roots: tuple[ConfiguredRoot, ...], *, timeout: float = DEFAULT_DISCOVERY_TIMEOUT
) -> tuple[tuple[WorkflowDescriptor, ...], tuple[WorkflowDiscoveryDiagnostic, ...]]:
    """Discover every configured candidate in a short-lived interpreter."""
    files, diagnostics = discover_files(roots, timeout=timeout)
    return (
        tuple(descriptor for file in files for descriptor in file.descriptors),
        tuple(item for file in files for item in file.diagnostics) + diagnostics,
    )


def discover_files(
    roots: tuple[ConfiguredRoot, ...],
    *,
    targets: tuple[tuple[str, Path], ...] | None = None,
    timeout: float = DEFAULT_DISCOVERY_TIMEOUT,
) -> tuple[tuple[FileDiscoveryResult, ...], tuple[WorkflowDiscoveryDiagnostic, ...]]:
    """Discover selected candidate files and retain their local import dependencies."""
    if not roots:
        return (), ()
    payload = {
        "roots": [
            {
                "alias": root.alias,
                "path": str(root.path),
                "target": str(root.target),
                "project": root.project,
                "id_prefix": root.id_prefix,
                "skipped": [str(path) for path in root.skipped],
            }
            for root in roots
        ],
        "targets": (
            [{"alias": alias, "path": str(path.resolve())} for alias, path in targets]
            if targets is not None
            else None
        ),
    }
    validate_discovery_timeout(timeout)
    with tempfile.TemporaryDirectory(prefix="avalanche-discovery-") as temp_dir:
        temp = Path(temp_dir)
        payload_path = temp / "request.json"
        result_path = temp / "result.json"
        assignment_path = temp / "assigned"
        stdout_path = temp / "stdout.log"
        stderr_path = temp / "stderr.log"
        payload_path.write_text(json.dumps(payload))
        with stdout_path.open("w+") as stdout, stderr_path.open("w+") as stderr:
            windows_job = create_kill_on_close_job()
            process: subprocess.Popen[str] | None = None
            terminated = False
            try:
                process = subprocess.Popen(
                    [
                        sys.executable,
                        "-m",
                        "runtime.operator.discovery",
                        "--worker",
                        str(payload_path),
                        str(result_path),
                        str(assignment_path),
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=stdout,
                    stderr=stderr,
                    text=True,
                    start_new_session=os.name != "nt",
                )
                assign_process(windows_job, process.pid)
                assignment_path.touch()
                try:
                    process.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    logger.warning(
                        "Workflow discovery timed out after %.1fs; "
                        "incomplete scan results were discarded",
                        timeout,
                    )
                    raise WorkflowDiscoveryTimeoutError(
                        (_discovery_failure(f"Discovery exceeded {timeout:.1f}s"),)
                    ) from None
                finally:
                    _terminate_discovery_process(process, windows_job)
                    terminated = True
            except BaseException:
                if process is not None and not terminated:
                    _terminate_discovery_process(process, windows_job)
                else:
                    close_job(windows_job)
                raise
            stdout.seek(0)
            stderr.seek(0)
            captured = _bounded_diagnostic(stderr.read() or stdout.read())

        if process.returncode != 0:
            raise WorkflowDiscoveryError(
                (_discovery_failure(captured or "Discovery worker failed"),)
            )
        try:
            result = json.loads(result_path.read_text())
            files = tuple(
                FileDiscoveryResult(
                    root_alias=item["root_alias"],
                    source_path=Path(item["source_path"]),
                    descriptors=tuple(
                        _descriptor_from_dict(descriptor) for descriptor in item["descriptors"]
                    ),
                    diagnostics=tuple(
                        WorkflowDiscoveryDiagnostic(**diagnostic)
                        for diagnostic in item["diagnostics"]
                    ),
                    dependencies=tuple(Path(path) for path in item["dependencies"]),
                )
                for item in result["files"]
            )
            diagnostics = tuple(
                WorkflowDiscoveryDiagnostic(**item) for item in result["diagnostics"]
            )
        except (OSError, KeyError, TypeError, json.JSONDecodeError) as exc:
            raise WorkflowDiscoveryError(
                (_discovery_failure(f"Invalid discovery result: {_format_exception(exc)}"),)
            ) from exc
        return files, diagnostics


def _terminate_discovery_process(
    process: subprocess.Popen[str], windows_job: WindowsJob | None
) -> None:
    if process.pid is None:
        close_job(windows_job)
        return
    if os.name != "nt":
        group_signalled = _signal_process_group(process.pid, 15)
        if not group_signalled and process.poll() is None:
            process.terminate()
        deadline = time.monotonic() + _DISCOVERY_TERMINATE_GRACE
        while time.monotonic() < deadline and _process_group_exists(process.pid):
            time.sleep(0.02)
        if _process_group_exists(process.pid):
            _signal_process_group(process.pid, 9)
        elif process.poll() is None:
            process.kill()
    else:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=_DISCOVERY_TERMINATE_GRACE)
            except subprocess.TimeoutExpired:
                process.kill()
    try:
        process.wait(timeout=_DISCOVERY_TERMINATE_GRACE)
    except subprocess.TimeoutExpired:
        pass
    close_job(windows_job)


def _signal_process_group(process_group: int, signal_number: int) -> bool:
    try:
        os.killpg(process_group, signal_number)
    except (ProcessLookupError, PermissionError):
        return False
    return True


def _process_group_exists(process_group: int) -> bool:
    try:
        os.killpg(process_group, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return False
    return True


def _bounded_diagnostic(value: str, limit: int = 4000) -> str:
    """Bound worker diagnostics; source file contents are never included."""
    return value.strip()[-limit:]


def _discovery_failure(message: str) -> WorkflowDiscoveryDiagnostic:
    return WorkflowDiscoveryDiagnostic(path="<discovery>", kind="import_error", message=message)


def load_builder(root: ConfiguredRoot, locator: WorkflowLocator):
    """Slice-1 compatibility seam: freshly import a scanned builder at call time."""
    file_path = (root.path / locator.relative_file).resolve()
    if not file_path.is_relative_to(root.path) or not file_path.is_file():
        raise KeyError(f"Workflow source is unavailable: {locator.relative_file}")
    _purge_modules_under(root.path)
    module = _import_file(file_path, resolve_import_root(root, file_path))
    builder = getattr(module, locator.builder_symbol, None)
    if (
        not callable(builder)
        or not getattr(builder, "__avalanche_workflow__", False)
        or builder.__module__ != module.__name__
    ):
        raise KeyError(f"Workflow builder is unavailable: {locator.builder_symbol}")
    return builder


def _split_alias(value: str) -> tuple[str | None, str]:
    if "=" not in value:
        return None, value
    alias, path = value.split("=", 1)
    if alias and path:
        return alias, path
    return None, value


def _iter_files(root: ConfiguredRoot) -> list[Path]:
    if root.target.is_file():
        return [root.target] if root.target.suffix == ".py" else []
    if not root.target.is_dir():
        return []

    candidates: list[Path] = []
    for directory, subdirectories, file_names in os.walk(root.target):
        subdirectories[:] = sorted(
            name
            for name in subdirectories
            if not is_excluded_directory(name) and Path(directory, name) not in root.skipped
        )
        candidates.extend(
            Path(directory, name)
            for name in file_names
            if name.endswith(".py") and not name.startswith("_")
        )
    return sorted(candidates)


def candidate_files(roots: tuple[ConfiguredRoot, ...]) -> tuple[tuple[str, Path], ...]:
    """Return every configured candidate once, with its root identity.

    A file listed beside its folder is in two targets of one root.
    """
    return tuple(
        dict.fromkeys(
            (root.alias, file_path.resolve())
            for root in roots
            for file_path in _iter_files(root)
        )
    )


def resolve_import_root(
    configured_root: ConfiguredRoot, source_file: str | Path | None = None
) -> Path:
    """Return the live import root for a configured target or source file."""
    target = configured_root.target.resolve()
    if source_file is None:
        if target.is_dir():
            package_marker = target / "__init__.py"
            if not package_marker.is_file():
                return target
            source = package_marker
        else:
            source = target
    else:
        source = Path(source_file).resolve()

    package = source.parent
    top_package: Path | None = None
    while (package / "__init__.py").is_file():
        top_package = package
        package = package.parent
    if top_package is not None:
        return package.resolve()
    return (target if target.is_dir() else configured_root.path).resolve()


def _package_module_name(file_path: Path) -> tuple[str, Path] | None:
    parts = [file_path.stem]
    parent = file_path.parent
    while (parent / "__init__.py").exists():
        parts.append(parent.name)
        parent = parent.parent
    if len(parts) == 1:
        return None
    return ".".join(reversed(parts)), parent


def _import_file(file_path: Path, import_root: Path):
    load_project_source()
    package_info = _package_module_name(file_path)
    if package_info is not None:
        module_name, import_root = package_info
        sys.path.insert(0, str(import_root))
        importlib.invalidate_caches()
        top_level = module_name.split(".", 1)[0]
        for loaded_name in tuple(sys.modules):
            if loaded_name == top_level or loaded_name.startswith(f"{top_level}."):
                sys.modules.pop(loaded_name, None)
        return importlib.import_module(module_name)

    # Match the run process: the configured import root, then the file's folder.
    sys.path.insert(0, str(import_root))
    sys.path.insert(0, str(file_path.parent))
    digest = hashlib.sha256(str(file_path).encode()).hexdigest()[:12]
    module_name = f"_avalanche_discovered_{digest}_{file_path.stem}"
    return import_source_file(module_name, file_path)


def _purge_modules_under(root: Path) -> None:
    for module_name, module in tuple(sys.modules.items()):
        module_file = getattr(module, "__file__", None)
        if module_file is None:
            continue
        path = _module_path_under(module_file, (root,))
        if path is not None and not is_path_in_excluded_directory(path.relative_to(root)):
            sys.modules.pop(module_name, None)


def _worker(payload: dict[str, Any]) -> dict[str, Any]:
    roots = tuple(
        ConfiguredRoot(
            alias=item["alias"],
            path=Path(item["path"]),
            target=Path(item["target"]),
            project=item["project"],
            id_prefix=item["id_prefix"],
            skipped=tuple(Path(path) for path in item["skipped"]),
        )
        for item in payload["roots"]
    )
    raw_targets = payload.get("targets")
    targets = (
        None
        if raw_targets is None
        else {(item["alias"], Path(item["path"]).resolve()) for item in raw_targets}
    )
    files: list[dict[str, Any]] = []
    baseline_sys_path = tuple(sys.path)
    source_roots = tuple(sorted({_configured_import_root(root) for root in roots}))
    scanned: set[tuple[str, Path]] = set()

    for root in roots:
        for file_path in _iter_files(root):
            resolved_file = file_path.resolve()
            candidate = (root.alias, resolved_file)
            if candidate in scanned or (targets is not None and candidate not in targets):
                continue
            scanned.add(candidate)
            _reset_discovery_import_state(source_roots, baseline_sys_path)
            file_descriptors: list[dict[str, Any]] = []
            file_diagnostics: list[dict[str, str]] = []
            try:
                relative_file = resolved_file.relative_to(root.path).as_posix()
            except ValueError:
                file_diagnostics.append(
                    _diagnostic(resolved_file, "import_error", "Path escapes root")
                )
                files.append(
                    _file_result(
                        root.alias,
                        resolved_file,
                        file_descriptors,
                        file_diagnostics,
                        (resolved_file,),
                    )
                )
                continue
            older_names: list[_OlderName] = []
            try:
                with (
                    _collect_older_names(older_names),
                    redirect_stdout(StringIO()),
                    redirect_stderr(StringIO()),
                ):
                    module = _import_file(
                        resolved_file, resolve_import_root(root, resolved_file)
                    )
            except Exception as exc:
                file_diagnostics.append(
                    _diagnostic(resolved_file, "import_error", _format_exception(exc))
                )
                files.append(
                    _file_result(
                        root.alias,
                        resolved_file,
                        file_descriptors,
                        file_diagnostics,
                        _loaded_dependencies(source_roots, resolved_file),
                    )
                )
                continue

            found = False
            for symbol, builder in sorted(vars(module).items()):
                if symbol.startswith("_") or not callable(builder):
                    continue
                if not getattr(builder, "__avalanche_workflow__", False):
                    continue
                if getattr(builder, "__module__", None) != module.__name__:
                    continue
                found = True
                try:
                    with warnings.catch_warnings(record=True) as caught:
                        warnings.simplefilter("always", MachineDiscoveryWarning)
                        with (
                            _collect_older_names(older_names),
                            redirect_stdout(StringIO()),
                            redirect_stderr(StringIO()),
                        ):
                            workflow = builder()
                    file_diagnostics.extend(
                        _diagnostic(resolved_file, "warning", str(item.message))
                        for item in caught
                        if issubclass(item.category, MachineDiscoveryWarning)
                    )
                    if not isinstance(workflow, Workflow):
                        raise TypeError("Marked builder did not return a Workflow")
                except Exception as exc:
                    file_diagnostics.append(
                        _diagnostic(resolved_file, "build_error", _format_exception(exc))
                    )
                    continue
                if workflow.cron is not None:
                    try:
                        croniter(workflow.cron)
                    except Exception as exc:
                        file_diagnostics.append(
                            _diagnostic(
                                resolved_file, "invalid_schedule", _format_exception(exc)
                            )
                        )
                        continue
                workflow_id = f"{root.id_prefix}{relative_file}::{symbol}"
                try:
                    descriptor = _descriptor_to_dict(
                        workflow_id, root.alias, relative_file, symbol, workflow
                    )
                except Exception as exc:
                    file_diagnostics.append(
                        _diagnostic(resolved_file, "build_error", _format_exception(exc))
                    )
                    continue
                file_descriptors.append(descriptor)
            if found and (notice := _older_names_notice(older_names, root.path)):
                file_diagnostics.append(_diagnostic(resolved_file, "warning", notice))
            if not found:
                file_diagnostics.append(
                    _diagnostic(
                        resolved_file,
                        "skipped",
                        "No workflows discovered in this file.",
                    )
                )
            files.append(
                _file_result(
                    root.alias,
                    resolved_file,
                    file_descriptors,
                    file_diagnostics,
                    _loaded_dependencies(source_roots, resolved_file),
                )
            )
    return {"files": files, "diagnostics": []}


@dataclass(frozen=True)
class _OlderName:
    """One use of an older argument name: the warning and the author's line."""

    warning: ConnectionNameDeprecationWarning
    filename: str
    line: int


@contextmanager
def _collect_older_names(found: list[_OlderName]) -> Iterator[None]:
    """Collect these warnings only; any other reaches the handler that was in place."""
    with warnings.catch_warnings():
        warnings.simplefilter("always", ConnectionNameDeprecationWarning)
        handler = warnings.showwarning

        def show(
            message: Warning | str,
            category: type[Warning],
            filename: str,
            lineno: int,
            file: TextIO | None = None,
            line: str | None = None,
        ) -> None:
            if isinstance(message, ConnectionNameDeprecationWarning):
                found.append(_OlderName(message, filename, lineno))
            else:
                handler(message, category, filename, lineno, file, line)

        warnings.showwarning = show
        yield


def _older_names_notice(caught: list[_OlderName], root: Path) -> str:
    """One notice for a flow file: each older name it uses, and every line that does."""
    renamed: dict[str, str] = {}
    lines: set[tuple[str, int]] = set()
    for item in caught:
        renamed[item.warning.older] = item.warning.name
        path = _module_path_under(item.filename, (root,))
        lines.add((item.filename if path is None else str(path.relative_to(root)), item.line))
    if not renamed:
        return ""
    changes = " and ".join(
        f"{older}= is now {name}=" for older, name in sorted(renamed.items())
    )
    where = ", ".join(f"{name}:{line}" for name, line in sorted(lines))
    return f"{changes} ({where}). The old names still work; a later release removes them."


def _configured_import_root(root: ConfiguredRoot) -> Path:
    target = root.target.resolve()
    if target.is_dir():
        package_marker = target / "__init__.py"
        if not package_marker.is_file():
            return root.path.resolve()
        source = package_marker
    else:
        source = target
    package = source.parent
    top_package: Path | None = None
    while (package / "__init__.py").is_file():
        top_package = package
        package = package.parent
    return package.resolve() if top_package is not None else root.path.resolve()


def _loaded_dependencies(source_roots: tuple[Path, ...], source_file: Path) -> tuple[Path, ...]:
    dependencies = {source_file}
    for module in tuple(sys.modules.values()):
        module_file = getattr(module, "__file__", None)
        if module_file is None:
            continue
        path = _module_path_under(module_file, source_roots)
        if path is not None:
            dependencies.add(path)
    return tuple(sorted(dependencies))


def _module_path_under(module_file: str, roots: tuple[Path, ...]) -> Path | None:
    try:
        path = Path(module_file)
        if not path.is_absolute():
            path = path.resolve()
        if any(path == root or path.is_relative_to(root) for root in roots):
            return path
    except (OSError, RuntimeError):
        return None
    return None


def _file_result(
    root_alias: str,
    source_path: Path,
    descriptors: list[dict[str, Any]],
    diagnostics: list[dict[str, str]],
    dependencies: tuple[Path, ...],
) -> dict[str, Any]:
    return {
        "root_alias": root_alias,
        "source_path": str(source_path),
        "descriptors": descriptors,
        "diagnostics": diagnostics,
        "dependencies": [str(path) for path in dependencies],
    }


def _reset_discovery_import_state(
    source_roots: tuple[Path, ...], baseline_sys_path: tuple[str, ...]
) -> None:
    """Start every file from the same path and local-source module state."""
    sys.path[:] = baseline_sys_path
    for root in source_roots:
        _purge_modules_under(root)
    importlib.invalidate_caches()


def _descriptor_to_dict(
    workflow_id: str,
    root_alias: str,
    relative_file: str,
    symbol: str,
    workflow: Workflow,
) -> dict[str, Any]:
    node_ids = workflow._topological_sort()
    standard_step_docstring_lines = node_docstring_lines_for_workflow(workflow, node_ids)
    node_source_code = node_source_code_for_workflow(
        workflow, node_ids
    ) | machine_source_code_for_workflow(workflow)
    agent_declarations = agent_declarations_for_workflow(workflow, node_ids)
    integration_declarations = integration_declarations_for_workflow(workflow, node_ids)
    classifier_metadata_json: list[list[str]] = []
    evaluation_metadata_json: list[list[str]] = []
    for node_id in node_ids:
        classifier_spec = getattr(workflow.nodes[node_id].node.fn, "__classifier_step__", None)
        if classifier_spec is not None:
            declaration = ClassifierDeclaration.model_validate(
                classifier_spec.declaration_metadata(workflow.classifier_defaults)
            )
            classifier_metadata_json.append([node_id, declaration.model_dump_json()])
        spec = getattr(workflow.nodes[node_id].node.fn, "__agent_step__", None)
        if spec is None:
            continue
        if spec.evaluations is not None:
            evaluation_declaration = spec.evaluations.declaration_metadata(
                workflow.classifier_defaults
            )
            evaluation_metadata_json.append([node_id, evaluation_declaration.model_dump_json()])
    from .registry import workflow_input_schema

    return {
        "machine_spec_json": workflow.machine_spec.model_dump_json()
        if workflow.machine_spec is not None
        else "",
        "key_fields": list(workflow.key_fields),
        "input_schema_json": workflow_input_schema(workflow),
        "input_declaration_json": input_declaration_for_workflow(workflow, node_ids),
        "workflow_id": workflow_id,
        "display_name": workflow.name,
        "locator": {
            "root_alias": root_alias,
            "relative_file": relative_file,
            "builder_symbol": symbol,
        },
        "node_ids": node_ids,
        "node_policies": [
            [nid, workflow.nodes[nid].node.policy.model_dump()] for nid in node_ids
        ],
        "node_runs": [
            [nid, spec.model_dump(mode="json")] for nid, spec in workflow.node_runs.items()
        ],
        "node_machines": [
            [nid, spec.model_dump(mode="json")] for nid, spec in workflow.node_machines.items()
        ],
        "node_waits": [
            [nid, spec.model_dump(mode="json", by_alias=True)]
            for nid, spec in workflow.node_waits.items()
        ],
        "graph": [[key, value] for key, value in workflow.graph.items()],
        "node_types": [[nid, workflow.nodes[nid].node.node_type.value] for nid in node_ids],
        "display_names": [[nid, node_display_name(workflow, nid)] for nid in node_ids],
        "node_slugs": [[nid, workflow.node_slugs[nid]] for nid in node_ids],
        "agent_node_ids": list(agent_declarations),
        "agent_declarations_json": [
            [node_id, declaration.model_dump_json()]
            for node_id, declaration in agent_declarations.items()
        ],
        "integration_declarations_json": [
            [node_id, declaration.model_dump_json()]
            for node_id, declaration in integration_declarations.items()
        ],
        "classifier_metadata_json": classifier_metadata_json,
        "evaluation_metadata_json": evaluation_metadata_json,
        "step_interface_json": list(step_interface_for_workflow(workflow, node_ids).items()),
        "map_specs": {
            key: spec.model_dump(mode="json")
            for key, spec in map_specs_for_workflow(workflow, node_ids).items()
        },
        "standard_step_docstring_lines": list(standard_step_docstring_lines.items()),
        "node_source_code": list(node_source_code.items()),
        "cron": workflow.cron,
        "webhook_path": workflow.webhook.path if workflow.webhook else None,
        "webhook_enabled": workflow.webhook is not None,
        "dataflow_spec_json": workflow.dataflow_spec.model_dump_json()
        if isinstance(workflow, DataflowWorkflow)
        else "",
    }


def _descriptor_from_dict(item: dict[str, Any]) -> WorkflowDescriptor:
    return WorkflowDescriptor(
        machine_spec_json=item["machine_spec_json"],
        input_schema_json=item["input_schema_json"],
        input_declaration_json=item["input_declaration_json"],
        workflow_id=item["workflow_id"],
        display_name=item["display_name"],
        locator=WorkflowLocator(**item["locator"]),
        node_ids=tuple(item["node_ids"]),
        key_fields=tuple(item["key_fields"]),
        node_policies=tuple(
            (key, StepPolicy.model_validate(value)) for key, value in item["node_policies"]
        ),
        node_runs=tuple(
            (key, RunOpSpec.model_validate(value)) for key, value in item["node_runs"]
        ),
        node_machines=tuple(
            (key, MachineOpSpec.model_validate(value)) for key, value in item["node_machines"]
        ),
        node_waits=tuple(
            (key, WaitSpec.model_validate(value)) for key, value in item["node_waits"]
        ),
        graph=tuple((key, tuple(value)) for key, value in item["graph"]),
        node_types=tuple((key, value) for key, value in item["node_types"]),
        display_names=tuple((key, value) for key, value in item["display_names"]),
        node_slugs=tuple((key, value) for key, value in item["node_slugs"]),
        agent_node_ids=tuple(item.get("agent_node_ids", ())),
        agent_declarations=tuple(
            (key, AgentDeclaration.model_validate_json(value))
            for key, value in item["agent_declarations_json"]
        ),
        integration_declarations=tuple(
            (key, StepIntegrations.model_validate_json(value))
            for key, value in item.get("integration_declarations_json", ())
        ),
        classifier_metadata_json=tuple(
            (key, value) for key, value in item.get("classifier_metadata_json", ())
        ),
        evaluation_metadata_json=tuple(
            (key, value) for key, value in item["evaluation_metadata_json"]
        ),
        map_specs=tuple(
            (key, MapSpec.model_validate(value)) for key, value in item["map_specs"].items()
        ),
        step_interface_json=tuple(
            (key, value) for key, value in item.get("step_interface_json", ())
        ),
        standard_step_docstring_lines=tuple(
            (key, value) for key, value in item.get("standard_step_docstring_lines", ())
        ),
        node_source_code=tuple((key, value) for key, value in item.get("node_source_code", ())),
        cron=item["cron"],
        webhook_path=item.get("webhook_path"),
        webhook_enabled=item.get("webhook_enabled", False),
        dataflow_spec_json=item["dataflow_spec_json"],
    )


def _diagnostic(path: Path, kind: str, message: str) -> dict[str, str]:
    return {"path": str(path), "kind": kind, "message": message}


def _format_exception(exc: Exception) -> str:
    message = str(exc)
    return f"{type(exc).__name__}: {message}" if message else type(exc).__name__


if __name__ == "__main__" and len(sys.argv) == 5 and sys.argv[1] == "--worker":
    os.environ.pop("PYTHONINSPECT", None)
    request_path = Path(sys.argv[2])
    result_path = Path(sys.argv[3])
    assignment_path = Path(sys.argv[4])
    assignment_deadline = time.monotonic() + 30.0
    while not assignment_path.exists():
        if time.monotonic() >= assignment_deadline:
            raise TimeoutError("Discovery process ownership was not confirmed")
        time.sleep(0.01)
    result = _worker(json.loads(request_path.read_text()))
    temporary_result = result_path.with_suffix(".tmp")
    temporary_result.write_text(json.dumps(result))
    temporary_result.replace(result_path)
