import avalanche as ava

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
