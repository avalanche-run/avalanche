import { ClaudeLogo } from "./ClaudeLogo";
import { agentRuntimeBadge } from "./agentRuntime";
import { capText } from "./capText";

/** The inspector header's runtime badge: "Claude Agent SDK | Opus 5.5". */
export function AgentRuntimeBadge({
  kind,
  model,
}: {
  kind: string | undefined;
  model: string | undefined;
}) {
  const badge = agentRuntimeBadge(kind, model);
  if (!badge) return null;
  const claude = kind === "claude_agent";
  return (
    <p
      className={`inspector-runtime m-0 mt-1.5 mr-2 inline-flex max-w-full items-center gap-1.5 rounded border px-1.5 py-0.5 font-mono text-[9px] ${
        claude
          ? "border-claude/30 bg-claude/10 text-claude"
          : "border-line bg-panel text-secondary"
      }`}
    >
      {capText(
        <>
          {claude && <ClaudeLogo className="size-3 shrink-0" />}
          <span className="shrink-0">{badge.runtime}</span>
          {badge.model && (
            <>
              <span aria-hidden="true" className="opacity-50">
                |
              </span>
              <span className="inspector-runtime-model min-w-0 [overflow-wrap:anywhere]">
                {badge.model}
              </span>
            </>
          )}
        </>,
      )}
    </p>
  );
}
