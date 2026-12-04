"""Iceberg metadata for every table version, with the ``iceberg`` extra installed.

Each version ``N`` of a table gets ``metadata/vN.metadata.json`` under the table's
folder, one manifest listing the data files that commit added, and one manifest
list. The metadata points at the table's own Parquet data files (nothing is
copied), so PyIceberg reads any version with no catalog::

    StaticTable.from_metadata("<lake>/tables/<table id>")          # latest version
    StaticTable.from_metadata("<lake>/tables/<table id>/metadata/v40.metadata.json")

The snapshot id of version ``N`` is ``N``. ``metadata/version-hint.text`` names the
latest committed version. The catalog's commit rows stay the truth: the files of
version ``N`` are written inside the transaction that commits it, so every
committed version has them, and versions committed before the extra was
installed are written from their commit records at the next commit.

This module is imported only when PyIceberg is installed; without the extra
nothing here runs.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from uuid import UUID

from pyiceberg.io import FileIO, OutputFile, load_file_io
from pyiceberg.io.pyarrow import (
    UnsupportedPyArrowTypeException,
    _pyarrow_to_schema_without_ids,
    parquet_file_to_data_file,
)
from pyiceberg.manifest import (
    ManifestEntry,
    ManifestEntryStatus,
    ManifestFile,
    write_manifest,
    write_manifest_list,
)
from pyiceberg.partitioning import UNPARTITIONED_PARTITION_SPEC
from pyiceberg.schema import Schema, assign_fresh_schema_ids
from pyiceberg.serializers import FromInputFile
from pyiceberg.table import TableProperties
from pyiceberg.table.metadata import TableMetadata, new_table_metadata
from pyiceberg.table.refs import MAIN_BRANCH, SnapshotRefType
from pyiceberg.table.snapshots import (
    Operation,
    Snapshot,
    SnapshotSummaryCollector,
    Summary,
    update_snapshot_summaries,
)
from pyiceberg.table.sorting import UNSORTED_SORT_ORDER
from pyiceberg.table.update import (
    AddSchemaUpdate,
    AddSnapshotUpdate,
    SetCurrentSchemaUpdate,
    SetPropertiesUpdate,
    SetSnapshotRefUpdate,
    update_table_metadata,
)

from ._catalog import write_file
from ._errors import TableSchemaError
from ._models import CONTROL_OPS, CommitRecord, TableDefinition
from ._schema import decode_schema, delta_layout

METADATA_FOLDER_NAME = "metadata"
VERSION_HINT_NAME = "version-hint.text"
_AVRO_COMPRESSION = TableProperties.WRITE_AVRO_COMPRESSION_DEFAULT
_SCHEMA_PROPERTY = "avalanche.schema-sha256"


def metadata_path(table_folder: Path, version: int) -> Path:
    """The Iceberg metadata file of table version ``version``."""
    return table_folder / METADATA_FOLDER_NAME / f"v{version}.metadata.json"


def write_registration(table_folder: Path, definition: TableDefinition) -> None:
    """Write version 0, the empty table, and point the version hint at it.

    Raises ``TableSchemaError`` when Iceberg cannot express the table's schema,
    so the table is refused at registration rather than at its first commit.
    """
    folder = _absolute(table_folder)
    _write_metadata(folder, 0, _initial_metadata(folder, definition))
    write_version_hint(folder, 0)


def write_version(
    table_folder: Path,
    definition: TableDefinition,
    record: CommitRecord,
    record_of: Callable[[int], CommitRecord],
    definition_of: Callable[[int], TableDefinition],
) -> None:
    """Write the metadata of the version ``record`` commits, inside its transaction.

    Earlier versions with no metadata yet (committed before the extra was
    installed) are written first, from ``record_of(version)``: their entries in
    the table's Delta log. ``definition_of(version)`` is the table's schema at
    a version (a replace may change it).
    """
    folder = _absolute(table_folder)
    io = load_file_io(location=str(folder))
    known = record.version - 1
    while known >= 0 and not metadata_path(folder, known).exists():
        known -= 1
    if known < 0:
        metadata = _initial_metadata(folder, definition)
        _write_metadata(folder, 0, metadata)
        known = 0
    else:
        metadata = FromInputFile.table_metadata(io.new_input(str(metadata_path(folder, known))))
    for version in range(known + 1, record.version):
        metadata = _append(io, folder, metadata, record_of(version), definition_of(version))
    _append(io, folder, metadata, record, definition_of(record.version))


def write_version_hint(table_folder: Path, version: int) -> None:
    """Point readers of the latest version at ``version``."""
    write_file(
        _absolute(table_folder) / METADATA_FOLDER_NAME / VERSION_HINT_NAME,
        str(version).encode("ascii"),
        replace=True,
    )


def _iceberg_schema(definition: TableDefinition) -> Schema:
    # The types the data files store (the Delta storage types), not the declared ones.
    _, arrow_schema = delta_layout(decode_schema(definition.arrow_schema), definition.name)
    try:
        return assign_fresh_schema_ids(_pyarrow_to_schema_without_ids(arrow_schema))
    except (UnsupportedPyArrowTypeException, TypeError, ValueError) as exc:
        raise TableSchemaError(
            f"table {definition.name!r}: the iceberg extra writes Iceberg metadata for every "
            f"table, and Iceberg cannot express this schema: {exc}"
        ) from exc


def _with_name_mapping(metadata: TableMetadata) -> TableMetadata:
    # Data files carry no Iceberg field ids; readers match their columns by name.
    return metadata.model_copy(
        update={
            "properties": {
                **metadata.properties,
                TableProperties.DEFAULT_NAME_MAPPING: (
                    metadata.schema().name_mapping.model_dump_json()
                ),
            }
        }
    )


def _initial_metadata(folder: Path, definition: TableDefinition) -> TableMetadata:
    schema = _iceberg_schema(definition)
    metadata = new_table_metadata(
        schema=schema,
        partition_spec=UNPARTITIONED_PARTITION_SPEC,
        sort_order=UNSORTED_SORT_ORDER,
        location=str(folder),
        properties={
            "avalanche.table": definition.name,
            "avalanche.table-id": definition.id,
            _SCHEMA_PROPERTY: definition.schema_sha256,
        },
        # The table id is "tbl_" + 32 hex digits: the same identity, as a UUID.
        table_uuid=UUID(hex=definition.id.removeprefix("tbl_")),
    )
    return _with_name_mapping(metadata)


def _append(
    io: FileIO,
    folder: Path,
    metadata: TableMetadata,
    record: CommitRecord,
    definition: TableDefinition,
) -> TableMetadata:
    """Add the snapshot of ``record`` (snapshot id = version) and write its files.

    A replace is an ``overwrite`` snapshot: its manifest list names only the
    files it adds, and its summary counts the parent's files as deleted. A
    replace that changes the schema first makes the new schema current.
    """
    version = record.version
    if record.op in CONTROL_OPS and not record.retire:
        # A position change without data: no snapshot, the same metadata as the parent.
        _write_metadata(folder, version, metadata)
        return metadata
    replace = record.op == "replace" or bool(record.retire)  # a forced reset empties it
    if replace and definition.schema_sha256 != metadata.properties.get(_SCHEMA_PROPERTY):
        schema_id = max(known.schema_id for known in metadata.schemas) + 1
        new_schema = _iceberg_schema(definition).model_copy(update={"schema_id": schema_id})
        metadata = _with_name_mapping(
            update_table_metadata(
                metadata,
                (
                    AddSchemaUpdate(schema_=new_schema),
                    SetCurrentSchemaUpdate(schema_id=schema_id),
                    SetPropertiesUpdate(updates={_SCHEMA_PROPERTY: definition.schema_sha256}),
                ),
            )
        )
    schema, spec = metadata.schema(), metadata.spec()
    parent = metadata.current_snapshot()
    manifests: list[ManifestFile] = [] if parent is None else parent.manifests(io)
    summary = SnapshotSummaryCollector()
    if replace:
        for manifest in manifests:
            for entry in manifest.fetch_manifest_entry(io, discard_deleted=True):
                summary.remove_file(entry.data_file, schema=schema, partition_spec=spec)
        manifests = []
    if record.add:
        with _durable(io, folder / METADATA_FOLDER_NAME / f"v{version}-m0.avro") as output:
            with write_manifest(
                format_version=metadata.format_version,
                spec=spec,
                schema=schema,
                output_file=output,
                snapshot_id=version,
                avro_compression=_AVRO_COMPRESSION,
            ) as writer:
                for file in record.add:
                    data_file = parquet_file_to_data_file(io, metadata, str(folder / file.key))
                    summary.add_file(data_file, schema=schema, partition_spec=spec)
                    writer.add(
                        ManifestEntry.from_args(
                            status=ManifestEntryStatus.ADDED,
                            snapshot_id=version,
                            sequence_number=None,
                            file_sequence_number=None,
                            data_file=data_file,
                        )
                    )
        manifests = [writer.to_manifest_file(), *manifests]
    manifest_list = folder / METADATA_FOLDER_NAME / f"v{version}-manifest-list.avro"
    with _durable(io, manifest_list) as output:
        with write_manifest_list(
            format_version=metadata.format_version,
            output_file=output,
            snapshot_id=version,
            parent_snapshot_id=None if parent is None else parent.snapshot_id,
            sequence_number=version,
            avro_compression=_AVRO_COMPRESSION,
        ) as list_writer:
            list_writer.add_manifests(manifests)
    snapshot = Snapshot(
        snapshot_id=version,
        parent_snapshot_id=None if parent is None else parent.snapshot_id,
        sequence_number=version,
        timestamp_ms=int(record.committed_at.timestamp() * 1000),
        manifest_list=str(manifest_list),
        summary=update_snapshot_summaries(
            Summary(
                operation=Operation.OVERWRITE if replace else Operation.APPEND,
                **summary.build(),
                **{
                    "avalanche.version": str(version),
                    "avalanche.writer": record.writer.id,
                    "avalanche.writer-seq": str(record.writer.seq),
                },
            ),
            previous_summary=None if parent is None else parent.summary,
        ),
        schema_id=metadata.current_schema_id,
    )
    updated = update_table_metadata(
        metadata,
        (
            AddSnapshotUpdate(snapshot=snapshot),
            SetSnapshotRefUpdate(
                snapshot_id=version,
                parent_snapshot_id=snapshot.parent_snapshot_id,
                ref_name=MAIN_BRANCH,
                type=SnapshotRefType.BRANCH,
            ),
        ),
        metadata_location=str(metadata_path(folder, version - 1)),
    )
    _write_metadata(folder, version, updated)
    return updated


def _write_metadata(folder: Path, version: int, metadata: TableMetadata) -> None:
    write_file(
        metadata_path(folder, version),
        metadata.model_dump_json(exclude_none=True).encode("utf-8"),
        replace=True,
    )


@contextmanager
def _durable(io: FileIO, target: Path) -> Iterator[OutputFile]:
    """An output for ``target``, synced to disk once written.

    Written in place (a manifest records its own path), and overwritten if it
    exists: only an attempt that never committed this version can have left
    it, and no committed metadata names it yet.
    """
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    target.unlink(missing_ok=True)
    yield io.new_output(str(target))
    descriptor = os.open(target, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _absolute(folder: Path) -> Path:
    # Iceberg metadata names files by absolute path.
    return Path(os.path.abspath(folder))
