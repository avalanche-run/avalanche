# Pre-rename local run

`state/` is a real local operator store from base `245c8b385` (before the
Directory rename). `make_fixture.py create` ran `flows/archived.py` there and
produced run `run_id.txt`; its saved outputs have the old manifest keys
(`workspaces`, `run_workspace`). Do not regenerate it with a newer base.
