import { Check, Copy } from "lucide-react";
import { useState } from "react";

import "./project.css";

const DOCS = "https://docs.avalanche.run/index";
// The cloud console's first screen copies the same prompt.
const PROMPT = "Set up an Avalanche project: https://avalanche.run/setup.md";
const PROJECT_FILE = `name = "hello"
flows = ["flow.py"]`;
const FLOW_FILE = `import avalanche as ava


@ava.step
def greet() -> str:
    return "Hello from Avalanche"


@ava.workflow
def hello():
    return greet()`;

function Copied({ text, label }: { text: string; label: string }) {
  const [result, setResult] = useState<"Copied" | "Copy failed">();
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(text);
      setResult("Copied");
    } catch {
      // Without a secure context there is no clipboard; the text can still be selected.
      setResult("Copy failed");
    }
  };
  return (
    <div className="first-project-copy">
      <pre>{text}</pre>
      <button type="button" aria-label={label} onClick={() => void copy()}>
        {result === "Copied" ? <Check aria-hidden="true" /> : <Copy aria-hidden="true" />}
        <span aria-live="polite">{result ?? "Copy"}</span>
      </button>
    </div>
  );
}

/** What an operator with no project shows. */
export function FirstProject() {
  return (
    <div className="project-page first-project" data-page="first-project">
      <h1 className="shell-page-title">Create your first project</h1>
      <p>
        This operator has no project yet. A new one shows up here by itself, without a restart.
      </p>
      <section className="project-panel" aria-label="With your coding agent">
        <h2 className="shell-label">With your coding agent</h2>
        <p>
          Paste this into Claude Code, Codex or another agent, in a new folder below the one
          where you started the operator.
        </p>
        <Copied text={PROMPT} label="Copy the prompt" />
      </section>
      <section className="project-panel" aria-label="By hand">
        <h2 className="shell-label">By hand</h2>
        <p>
          Create a folder below the one where you started the operator, with these two files.
        </p>
        <h3>avalanche.toml</h3>
        <Copied text={PROJECT_FILE} label="Copy avalanche.toml" />
        <h3>flow.py</h3>
        <Copied text={FLOW_FILE} label="Copy flow.py" />
      </section>
      <a href={DOCS} target="_blank" rel="noreferrer">
        Read the documentation
      </a>
    </div>
  );
}
