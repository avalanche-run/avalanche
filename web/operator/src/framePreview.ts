import type { FramePreviewV2 } from "./generated/operator";
import type { JsonValue } from "./stepInterface";

/**
 * A data frame a result refers to: the shared codec's `frame` value, which every
 * host returns in place of the frame's rows. Only the fields the UI shows are typed;
 * the whole object travels back to the host unchanged to ask for its preview.
 */
export interface FrameRef {
  kind: "frame";
  owner: { run: string; entry: number | null };
  sha256: string;
  rows: number;
  chunks: number;
  /** Stored (Parquet) bytes. */
  bytes: number;
  /** "polars.DataFrame", "pyarrow.Table", "pyarrow.RecordBatch" or "dataframely.DataFrame". */
  type: string;
  /** The reference exactly as the result carried it. */
  json: { [key: string]: JsonValue };
}

export type FramePreviewCell = string | number | boolean | null;

/** The schema and first rows of a stored frame, bounded by the host. */
export interface FramePreview {
  frameType: string;
  columns: { name: string; type: string }[];
  rows: FramePreviewCell[][];
  totalRows: number;
  totalColumns: number;
  chunks: number;
  /** Columns, rows or a cell's text were cut to fit the host's bounds. */
  truncated: boolean;
}

/** A frame found in a result, and where (`""` for the result itself). */
export interface FoundFrame {
  path: string;
  ref: FrameRef;
}

const MAX_FOUND_FRAMES = 8;
const MAX_VISITED_VALUES = 2_000;

function frameRefOf(value: JsonValue): FrameRef | undefined {
  if (typeof value !== "object" || value === null || Array.isArray(value)) return undefined;
  if (value.kind !== "frame") return undefined;
  const owner = value.owner;
  if (
    typeof owner !== "object" ||
    owner === null ||
    Array.isArray(owner) ||
    typeof owner.run !== "string" ||
    !(owner.entry === null || typeof owner.entry === "number") ||
    typeof value.sha256 !== "string" ||
    typeof value.rows !== "number" ||
    typeof value.chunks !== "number" ||
    typeof value.bytes !== "number" ||
    typeof value.type !== "string"
  )
    throw new Error("A frame reference in the result is malformed");
  return {
    kind: "frame",
    owner: { run: owner.run, entry: owner.entry },
    sha256: value.sha256,
    rows: value.rows,
    chunks: value.chunks,
    bytes: value.bytes,
    type: value.type,
    json: value,
  };
}

/** The frames a decoded result refers to, the result itself first, at most eight. */
export function findFrames(value: JsonValue): FoundFrame[] {
  const found: FoundFrame[] = [];
  const pending: { path: string; value: JsonValue }[] = [{ path: "", value }];
  let visited = 0;
  while (pending.length && found.length < MAX_FOUND_FRAMES && visited < MAX_VISITED_VALUES) {
    const next = pending.shift()!;
    visited += 1;
    const ref = frameRefOf(next.value);
    if (ref) {
      found.push({ path: next.path, ref });
    } else if (Array.isArray(next.value)) {
      next.value.forEach((item, index) =>
        pending.push({ path: `${next.path}[${index}]`, value: item }),
      );
    } else if (typeof next.value === "object" && next.value !== null) {
      for (const [key, item] of Object.entries(next.value))
        pending.push({ path: next.path ? `${next.path}.${key}` : key, value: item });
    }
  }
  return found;
}

function isCell(value: unknown): value is FramePreviewCell {
  return (
    value === null ||
    typeof value === "string" ||
    typeof value === "number" ||
    typeof value === "boolean"
  );
}

/** Validate a wire preview once; a malformed preview is a host contract violation. */
export function mapFramePreview(preview: FramePreviewV2): FramePreview {
  const rows: unknown = JSON.parse(preview.rowsJson);
  if (
    !Array.isArray(rows) ||
    !rows.every(
      (row) => Array.isArray(row) && row.length === preview.columns.length && row.every(isCell),
    )
  )
    throw new Error("Frame preview rows do not match its columns");
  return {
    frameType: preview.frameType,
    columns: preview.columns.map((column) => ({ name: column.name, type: column.type })),
    rows: rows as FramePreviewCell[][],
    totalRows: Number(preview.totalRows),
    totalColumns: preview.totalColumns,
    chunks: preview.chunks,
    truncated: preview.truncated,
  };
}
