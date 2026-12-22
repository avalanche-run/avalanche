import { X } from "lucide-react";
import { useEffect, useState } from "react";

import type { CatalogSnapshotMsg } from "./model";

function diagnosticKey(catalog: CatalogSnapshotMsg): string {
  return catalog.diagnostics
    .filter((diagnostic) => diagnostic.kind !== "skipped")
    .map(
      (diagnostic) => `${diagnostic.kind}\u0000${diagnostic.path}\u0000${diagnostic.message}`,
    )
    .join("\u0001");
}

/** What the last scan could not load, until it is dismissed; new issues show again. */
export function ReloadIssues({
  catalog,
  visible,
}: {
  catalog: CatalogSnapshotMsg;
  visible: boolean;
}) {
  const [dismissedDiagnosticKey, setDismissedDiagnosticKey] = useState<string>();
  const visibleDiagnostics = catalog.diagnostics.filter(
    (diagnostic) => diagnostic.kind !== "skipped",
  );
  const currentDiagnosticKey = diagnosticKey(catalog);

  useEffect(() => {
    if (!currentDiagnosticKey) setDismissedDiagnosticKey(undefined);
  }, [currentDiagnosticKey]);

  if (
    !visible ||
    visibleDiagnostics.length === 0 ||
    dismissedDiagnosticKey === currentDiagnosticKey
  )
    return null;
  return (
    <details
      className="diagnostics relative m-2 rounded border border-warning-line bg-warning-surface p-[9px] text-[10px] [&>summary]:cursor-pointer [&>summary]:pr-6 [&>summary]:text-amber [&>div]:mt-[9px] [&>div]:border-t [&>div]:border-warning-line [&>div]:pt-2 [&_strong]:block [&_span]:block [&_span]:overflow-hidden [&_span]:text-ellipsis [&_span]:font-mono [&_span]:text-[8px] [&_span]:text-warning-muted [&_p]:mt-1 [&_p]:mb-0 [&_p]:text-warning-ink"
      open
    >
      <summary>
        {visibleDiagnostics.length} reload issue
        {visibleDiagnostics.length === 1 ? "" : "s"}
      </summary>
      <button
        type="button"
        className="absolute top-1.5 right-1.5 grid size-5 cursor-pointer place-items-center rounded text-amber hover:bg-warning-hover focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-amber"
        aria-label="Dismiss reload issues"
        onClick={() => setDismissedDiagnosticKey(currentDiagnosticKey)}
      >
        <X aria-hidden="true" className="size-3" strokeWidth={2} />
      </button>
      {visibleDiagnostics.map((diagnostic) => (
        <div key={`${diagnostic.path}-${diagnostic.kind}`}>
          <strong>{diagnostic.kind.replaceAll("_", " ")}</strong>
          <span>{diagnostic.path}</span>
          <p>{diagnostic.message}</p>
        </div>
      ))}
    </details>
  );
}
