import sys
import time
from pathlib import Path

from avalanche.runtime import Rerun
from runtime.operator.models import RunStatus
from runtime.operator.operator import Operator

root = Path(sys.argv[2]) if len(sys.argv) > 2 else Path(__file__).parent


def main():
    flows = root / "flows"
    flows.mkdir(parents=True, exist_ok=True)
    (root / "state").mkdir(exist_ok=True)
    source = """import avalanche as ava
Snapshot = getattr(ava, "Directory", ava.Workspace)
@ava.source
def write() -> Snapshot:
    directory = Snapshot()
    (directory.path / "from-old-run.txt").write_text("preserved old data")
    return directory
@ava.step
def read(directory: Snapshot) -> str:
    return (directory.path / "from-old-run.txt").read_text()
@ava.workflow
def archived():
    return read(write())
"""
    (flows / "archived.py").write_text(source)
    op = Operator(
        [str(flows)],
        watch=False,
        schedule=False,
        webhook_port=0,
        state_db=root / "state/state.db",
        prepare_timeout=30,
    )
    try:
        if sys.argv[1] == "create":
            rid = op.start_run("archived")
            for _ in range(600):
                run = op.get_run(rid)
                if run.status in {RunStatus.SUCCESS, RunStatus.FAILED, RunStatus.CANCELLED}:
                    print("OLD SOURCE:", rid, run.status)
                    assert run.status is RunStatus.SUCCESS
                    (root / "run_id.txt").write_text(rid)
                    break
                time.sleep(0.05)
            else:
                raise RuntimeError("timeout")
        else:
            rid = (root / "run_id.txt").read_text()
            try:
                new = op.start_run(
                    "archived", rerun=Rerun(run_id=rid, start=("read",), mode="autorun")
                )
                print("UNEXPECTED rerun accepted", new)
            except Exception as exc:
                print("HEAD REFUSAL:", type(exc).__name__, str(exc))
    finally:
        op.close()


if __name__ == "__main__":
    main()
