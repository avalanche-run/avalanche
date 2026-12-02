"""Named tables: Parquet data files plus create-only commit records, one per version.

Many runs append to a table at once; each commit is the next exact version. A
long step commits every N rows with ``Table.writer(commit_every=N)`` and resumes
after a killed worker without repeating a committed seq. A run and its reruns
read the version they first read (a hold). Locally the catalog is SQLite under
``lake/tables/`` beside ``state.db``.
"""

from ._catalog import (
    CATALOG_FILE_NAME,
    TABLES_FOLDER_NAME,
    LocalTableCatalog,
    RegisteredTable,
    WriterCommit,
)
from ._errors import (
    SeqCommittedError,
    TableError,
    TableHeldError,
    TableNameError,
    TableNotFoundError,
    TableSchemaError,
    TableScopeError,
    TableVersionNotFoundError,
    TableWriterResumeError,
)
from ._models import (
    CommitFile,
    CommitRecord,
    CommitWriter,
    DroppedTable,
    TableColumn,
    TableDefinition,
    TableHold,
    TableInfo,
    TableVersion,
)
from ._schema import TableRows, TableSchema
from ._scope import TableScope, current_table_scope, require_table_scope, table_scope
from ._table import Table, TableRead, TableReadProvider, TableWriter

__all__ = [
    "CATALOG_FILE_NAME",
    "TABLES_FOLDER_NAME",
    "CommitFile",
    "CommitRecord",
    "CommitWriter",
    "DroppedTable",
    "LocalTableCatalog",
    "RegisteredTable",
    "SeqCommittedError",
    "Table",
    "TableColumn",
    "TableDefinition",
    "TableError",
    "TableHeldError",
    "TableHold",
    "TableInfo",
    "TableNameError",
    "TableNotFoundError",
    "TableRead",
    "TableReadProvider",
    "TableRows",
    "TableSchema",
    "TableSchemaError",
    "TableScope",
    "TableScopeError",
    "TableVersion",
    "TableVersionNotFoundError",
    "TableWriter",
    "TableWriterResumeError",
    "WriterCommit",
    "current_table_scope",
    "require_table_scope",
    "table_scope",
]
