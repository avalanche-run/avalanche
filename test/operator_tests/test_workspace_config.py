"""Workspace selection precedence without CLI copy assertions."""

import pytest

from runtime.operator.discovery import candidate_files, launch_folder_roots
from runtime.operator.workspace_config import select_workflow_targets


def _with_project(folder):
    (folder / "avalanche.toml").write_text('flows = ["flow.py"]\n')
    return launch_folder_roots(folder)


def test_workspace_resolution_and_explicit_target_precedence(tmp_path):
    flows = tmp_path / "src"
    nested = flows / "nested"
    nested.mkdir(parents=True)
    config = tmp_path / "pyproject.toml"
    config.write_text('[tool.avalanche]\nflow_targets = ["src"]\n')
    selection = select_workflow_targets([], working_directory=nested)
    assert selection.paths == (str(flows),)

    # A project file in the same folder wins over the older pyproject setting, and a
    # nearer pyproject.toml that sets no targets does not hide it.
    project = tmp_path / "avalanche.toml"
    project.write_text('name = "orders"\nflows = ["./src/nested"]\n')
    (flows / "pyproject.toml").write_text('[project]\nname = "inner"\n')
    selection = select_workflow_targets([], working_directory=nested)
    assert (selection.paths, selection.config_path) == ((str(nested),), project)
    # Without its flows list, the project file stops the command and proposes the list
    # from the files that import Avalanche, read as text and never imported.
    (nested / "flow.py").write_text("import avalanche as ava\nraise SystemExit('imported')\n")
    (tmp_path / "report.py").write_text("from avalanche import workflow\n")
    (tmp_path / "setup.py").write_text("import avalanche_tools\n")
    project.write_text('name = "orders"\n')
    with pytest.raises(ValueError, match=r'flows = \["report.py", "src/nested"\]'):
        select_workflow_targets([], working_directory=nested)
    project.unlink()
    assert select_workflow_targets([], working_directory=nested).paths == (str(flows),)

    # Below a folder in no project, each project gives its own flow paths. A flow file
    # outside them is in a project named after the folder; other scripts are left alone.
    team = tmp_path.parent / f"{tmp_path.name}-team"
    for name in ("orders", "billing"):
        (team / name / "src").mkdir(parents=True)
        (team / name / "avalanche.toml").write_text('flows = ["src"]\n')
        (team / name / "scratch.py").write_text("import avalanche\n")
    (team / "tool.py").write_text("import os\n")
    roots = select_workflow_targets([str(team)]).roots
    assert [(root.project, root.alias, root.target) for root in roots] == [
        ("billing", "billing-src", team / "billing/src"),
        ("orders", "orders-src", team / "orders/src"),
    ]
    (team / "loose.py").write_text("import avalanche\n")
    roots = select_workflow_targets([str(team)]).roots
    assert (roots[0].project, roots[0].target) == (team.name, team)
    assert [path for alias, path in candidate_files(roots) if alias == roots[0].alias] == [
        team / "loose.py",
        team / "tool.py",
    ]
    (team / "billing/avalanche.toml").write_text('name = "orders"\nflows = ["src"]\n')
    with pytest.raises(ValueError, match="Two projects are named 'orders'"):
        select_workflow_targets([str(team)])

    # With nothing named and no project file at or above it, a folder gives only its
    # projects, never its loose files, and no project at all is fine when allowed.
    with pytest.raises(ValueError, match="No workflow targets configured"):
        select_workflow_targets([], working_directory=team)
    (team / "billing/avalanche.toml").unlink()
    alone = select_workflow_targets([], working_directory=team, allow_none=True)
    (team / "billing/avalanche.toml").write_text('flows = ["src"]\n')
    # Neither an excluded folder nor one deeper than the bounded look adds a project.
    for hidden in ("node_modules/package", "a/b/c/d/e"):
        (team / hidden / "src").mkdir(parents=True)
        (team / hidden / "src/flow.py").write_text("import avalanche\n")
        (team / hidden / "avalanche.toml").write_text('flows = ["src"]\n')
    both = select_workflow_targets([], working_directory=team, allow_none=True)
    # One more project leaves the IDs of the others as they were.
    assert [(root.target, root.id_prefix) for root in alone.roots] == [
        (team / "orders/src", "orders-src/")
    ]
    assert [root.id_prefix for root in both.roots] == ["billing-src/", "orders-src/"]
    empty = team / "orders/src"
    (team / "orders/avalanche.toml").unlink()
    none = select_workflow_targets([], working_directory=empty, allow_none=True)
    assert (none.paths, none.roots, none.launch_folder) == ((), (), empty)
    # A project made in the folder itself has the IDs its next start gives it.
    (empty / "flow.py").write_text("import avalanche\n")
    assert [root.id_prefix for root in _with_project(empty)] == [""]

    config.write_text("invalid TOML")
    explicit = select_workflow_targets([str(flows)], working_directory=nested)
    assert explicit.paths == (str(flows),)
    with pytest.raises(ValueError):
        select_workflow_targets([], working_directory=nested)


@pytest.mark.parametrize(
    ("config_name", "config"),
    [
        ("pyproject.toml", "[tool.avalanche]\nflow_targets = []\n"),
        ("pyproject.toml", '[tool.avalanche]\nflow_targets = ["missing.py"]\n'),
        ("avalanche.toml", 'name = "orders"\n'),
        ("avalanche.toml", "flows = []\n"),
        ("avalanche.toml", 'flows = ["missing.py"]\n'),
        ("avalanche.toml", 'flows = ["../outside"]\n'),
    ],
)
def test_workspace_never_silently_scans_an_unconfigured_target(tmp_path, config_name, config):
    (tmp_path.parent / "outside").mkdir(exist_ok=True)
    (tmp_path / config_name).write_text(config)
    with pytest.raises(ValueError):
        select_workflow_targets([], working_directory=tmp_path)
