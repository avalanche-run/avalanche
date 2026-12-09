import { firstInstructionLine, parseAgentDeclaration } from "./GraphCanvas";
import { isUnknownRecord } from "./guards";

/** What an agent step's runtime badge says: the runtime, then the step's model when known. */
export interface AgentRuntimeBadgeText {
  runtime: string;
  model?: string;
}

/**
 * The runtime badge for an agent step, or nothing when it has nothing to say.
 *
 * Claude Agent SDK and OpenAI Agents SDK steps always get one; their provider is fixed, so
 * the badge names only the model. A PredictRLM step's provider varies, so its badge shows
 * the model as declared (`anthropic/claude-opus-5-5`), and only when one is declared.
 */
export function agentRuntimeBadge(
  kind: string | undefined,
  model: string | undefined,
): AgentRuntimeBadgeText | undefined {
  const declared = model || undefined;
  if (kind === "claude_agent")
    return { runtime: "Claude Agent SDK", model: declared && claudeModelName(declared) };
  if (kind === "openai_agent") return { runtime: "OpenAI Agents SDK", model: declared };
  if (kind === "predict_rlm" && declared) return { runtime: "Agent", model: declared };
  return undefined;
}

// claude-<family>-<major>[-<minor>][-<yyyymmdd>], such as claude-opus-5-5 or
// claude-sonnet-4-20250514.
const CLAUDE_MODEL_ID = /^claude-([a-z]+)-(\d+)(?:-(\d{1,2}))?(?:-\d{8})?$/;

/** A Claude model id as a short readable name ("Opus 5.5"); any other id as declared. */
export function claudeModelName(id: string): string {
  const match = CLAUDE_MODEL_ID.exec(id);
  if (!match) return id;
  const [, family, major, minor] = match;
  return `${family[0].toUpperCase()}${family.slice(1)} ${major}${minor ? `.${minor}` : ""}`;
}

/** The name of one declared model (a declaration's `model.main` or `model.sub`). */
export function declaredModelName(value: unknown): string | undefined {
  if (!isUnknownRecord(value)) return undefined;
  const identity = value.identity;
  if (typeof identity === "string") return identity;
  if (!isUnknownRecord(identity)) return undefined;
  if (typeof identity.name === "string") return identity.name;
  if (typeof identity.model === "string") return identity.model;
  return typeof identity.type === "string" ? identity.type : undefined;
}

/**
 * An agent declaration's main model, for hosts that build a run topology's `agentModels`
 * from the deployment's declarations. The local operator records the same value.
 */
export function agentDeclarationModel(declarationJson: string): string | undefined {
  const declaration = decorationDeclaration(declarationJson);
  const models = isUnknownRecord(declaration?.model) ? declaration.model : undefined;
  return declaredModelName(models?.main) || undefined;
}

/**
 * An agent declaration's description line, for hosts that build a run topology's
 * `agentInstructionLines` from the deployment's declarations. The definition view shows the
 * same line, and the local operator records it for its runs.
 */
export function agentDeclarationInstructionLine(declarationJson: string): string | undefined {
  return firstInstructionLine(decorationDeclaration(declarationJson)?.instructions);
}

// The run view's badge and description only decorate a card; the declaration card reports a
// malformed declaration.
function decorationDeclaration(declarationJson: string) {
  try {
    return parseAgentDeclaration(declarationJson);
  } catch {
    return undefined;
  }
}
