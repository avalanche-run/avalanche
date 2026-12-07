/** The code a step's failure names itself by when its agent called `fail_step`. */
export const AGENT_COULD_NOT_FINISH = "agent_could_not_finish";

/** What the run views say for an agent that couldn't finish its task. */
export const AGENT_COULD_NOT_FINISH_LABEL = "Agent couldn't finish";

// Labels for failure codes a step's error names itself by; other codes show as words.
const ERROR_CODE_LABELS: Readonly<Record<string, string>> = {
  [AGENT_COULD_NOT_FINISH]: AGENT_COULD_NOT_FINISH_LABEL,
  decision_timeout: "Decision timed out",
};

export function errorCodeLabel(code: string): string {
  return Object.hasOwn(ERROR_CODE_LABELS, code)
    ? ERROR_CODE_LABELS[code]
    : code.replaceAll("_", " ");
}

/**
 * Whether a step failed because its agent decided it couldn't do its task (it
 * called `fail_step`), not because it crashed. Every run view shows such a step
 * as a warning; every other failure, named or not, stays an error.
 */
export function agentCouldNotFinish(
  step: { status?: string; errorCode?: string } | undefined,
): boolean {
  return step?.status === "failed" && step.errorCode === AGENT_COULD_NOT_FINISH;
}
