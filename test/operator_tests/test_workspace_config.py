"""Workspace selection precedence without CLI copy assertions."""

import pytest

from runtime.operator.discovery import candidate_files
from runtime.operator.workspace_config import select_workflow_targets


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

    # One operator serves one project: the flows of two projects are refused, also
    # through a folder in no project that holds both.
    team = tmp_path.parent / f"{tmp_path.name}-team"
    for name in ("orders", "billing"):
        (team / name / "src").mkdir(parents=True)
        (team / name / "avalanche.toml").write_text('flows = ["src"]\n')
        (team / name / "scratch.py").write_text("import avalanche\n")
    (team / "tool.py").write_text("import os\n")
    with pytest.raises(ValueError, match="These flows belong to 2 projects: billing, orders"):
        select_workflow_targets([str(team)])
    with pytest.raises(ValueError, match="belong to 2 projects"):
        select_workflow_targets([str(team / "orders/src"), str(team / "billing/src")])
    # A flow file outside the one project left makes its folder a second project.
    (team / "billing/avalanche.toml").unlink()
    with pytest.raises(ValueError, match="belong to 2 projects"):
        select_workflow_targets([str(team)])
    # Without it, the folder gives the flow paths of its one project; other scripts are
    # left alone.
    (team / "billing/scratch.py").unlink()
    roots = select_workflow_targets([str(team)]).roots
    assert [(root.project, root.id_prefix, root.target) for root in roots] == [
        ("orders", "", team / "orders/src")
    ]

    # With nothing named and no project file at or above it, the command stops; ava dev
    # says to start inside a project.
    with pytest.raises(ValueError, match="No workflow targets configured"):
        select_workflow_targets([], working_directory=team)
    with pytest.raises(ValueError, match="No avalanche.toml here or in a parent folder"):
        select_workflow_targets([], working_directory=team, allow_none=True)
    # Files of one folder share its root, so listing another, or the folder with one of
    # them, changes no ID. Naming the folder that holds the project gives the IDs a
    # start inside the project gives.
    orders = team / "orders"
    for file in ("scratch.py", "refunds.py", "src/a.py", "src/b.py"):
        (orders / file).write_text("import avalanche\n")
    sources = ["src/a.py", "src/b.py"]
    for flows_list, own, expected in (
        ('["scratch.py"]', "", ["scratch.py"]),
        ('["scratch.py", "refunds.py"]', "", ["scratch.py", "refunds.py"]),
        ('["src/a.py", "src/b.py"]', "", sources),
        ('["src/a.py", "src"]', "", sources),
        ('["scratch.py", "src"]', "orders/", ["scratch.py", *sources]),
    ):
        (orders / "avalanche.toml").write_text(f"flows = {flows_list}\n")
        named = select_workflow_targets([str(team)]).roots
        inside = select_workflow_targets([], working_directory=orders).roots
        assert inside[0].id_prefix == own
        assert [root.id_prefix for root in named] == [root.id_prefix for root in inside]
        for roots in (named, inside):
            files = [path for _, path in candidate_files(roots) if path.is_relative_to(orders)]
            assert files == [orders / file for file in expected]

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
