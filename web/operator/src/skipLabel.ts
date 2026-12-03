/**
 * The label of a skipped step. A data-flow table whose inputs did not change is
 * skipped with a reason starting "unchanged"; it reads as Unchanged, not Skipped.
 */
export function skipLabel(reason: string): string {
  const unchanged = /^unchanged:\s*/.exec(reason);
  return unchanged ? `Unchanged: ${reason.slice(unchanged[0].length)}` : `Skipped: ${reason}`;
}
