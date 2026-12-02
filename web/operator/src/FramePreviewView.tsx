import { useCallback } from "react";

import type { OperatorApi } from "./api";
import { capText } from "./capText";
import type { FoundFrame, FramePreviewCell } from "./framePreview";
import { useRead } from "./MachineWorkspace";

const NUMBER = new Intl.NumberFormat("en-US");

function plural(count: number, singular: string) {
  return `${NUMBER.format(count)} ${count === 1 ? singular : `${singular}s`}`;
}

function storedSize(bytes: number) {
  if (bytes < 1024 * 1024) return `${NUMBER.format(Math.ceil(bytes / 1024))} KiB`;
  return `${NUMBER.format(Math.round(bytes / (1024 * 1024)))} MiB`;
}

function Cell({ value }: { value: FramePreviewCell }) {
  if (value === null) return <span className="text-muted">null</span>;
  return <>{String(value)}</>;
}

/**
 * A data frame a step returned: its size from the reference, and, when the host
 * previews frames, its schema and first rows (read from the frame's first chunk).
 * The same component serves a flow step and a machine state entry's step.
 */
export function FramePreviewView({ api, frame }: { api: OperatorApi; frame: FoundFrame }) {
  const { ref, path } = frame;
  const load = useCallback((signal: AbortSignal) => api.previewFrame!(ref, signal), [api, ref]);
  const read = useRead(api.previewFrame ? load : undefined);
  const preview = read.value;
  const label = path ? `Frame ${path}` : "Frame";
  return (
    <div className="min-w-0" role="group" aria-label={label}>
      <div className="flex min-w-0 flex-wrap items-baseline gap-x-2 gap-y-1">
        <strong className="text-[11px] font-semibold text-ink">{label}</strong>
        <code className="font-mono text-[10px] text-muted">{ref.type}</code>
        {preview?.truncated && (
          <span
            className="avalanche-cap-center rounded border border-line px-1 font-mono text-[8px] text-muted uppercase"
            title="Columns, rows or long cells were cut to keep the preview small."
          >
            {capText(<>Truncated preview</>)}
          </span>
        )}
      </div>
      <p className="m-0 mt-1 text-[10px] text-muted" aria-label="Frame size">
        {plural(ref.rows, "row")}
        {preview ? ` · ${plural(preview.totalColumns, "column")}` : ""}
        {` · ${plural(ref.chunks, "chunk")} · ${storedSize(ref.bytes)} stored`}
      </p>
      {!api.previewFrame ? null : read.error !== undefined ? (
        <p className="m-0 mt-1.5 text-[11px] text-muted" role="status">
          Preview unavailable: {read.error}
        </p>
      ) : !preview ? (
        <p className="m-0 mt-1.5 text-[11px] text-muted" role="status">
          Loading preview…
        </p>
      ) : (
        <>
          <div className="mt-1.5 max-h-96 min-w-0 overflow-auto rounded bg-canvas">
            <table
              aria-label={`${label} preview`}
              className="border-collapse text-left font-mono text-[10px] whitespace-nowrap"
            >
              <thead className="sticky top-0 bg-canvas">
                <tr>
                  {preview.columns.map((column, index) => (
                    <th
                      key={index}
                      scope="col"
                      className="border-b border-line px-2 py-1 align-bottom font-semibold text-ink"
                    >
                      <span className="block">{column.name}</span>
                      <span className="block font-normal text-muted">{column.type}</span>
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {preview.rows.map((row, rowIndex) => (
                  <tr key={rowIndex}>
                    {row.map((cell, cellIndex) => (
                      <td
                        key={cellIndex}
                        className={`max-w-80 overflow-hidden border-b border-line/50 px-2 py-0.5 text-ellipsis text-secondary${typeof cell === "number" ? " text-right tabular-nums" : ""}`}
                      >
                        <Cell value={cell} />
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <p className="m-0 mt-1 text-[10px] text-muted" aria-label="Preview extent">
            {`First ${plural(preview.rows.length, "row")} of ${NUMBER.format(preview.totalRows)}`}
            {preview.columns.length < preview.totalColumns
              ? `, first ${NUMBER.format(preview.columns.length)} columns of ${NUMBER.format(preview.totalColumns)}`
              : ""}
          </p>
        </>
      )}
    </div>
  );
}
