import { capText } from "./capText";
import { useCallback, useMemo } from "react";
import { LoaderCircle, Paperclip, SlidersHorizontal, X } from "lucide-react";

import type { OperatorApi } from "./api";
import { useRead, useReadOnReturn } from "./MachineWorkspace";
import type { FlowInfoMsg, RunInputMsg, RunSnapshotMsg } from "./model";
import type { InputDraft } from "./useInputDraft";
import { useInputFieldEditor, type InputFieldEditor } from "./useInputFieldEditor";
import { Markdown } from "./Markdown";
import { DeclaredSchema } from "./StepInterfacePanel";
import type { JsonSchema } from "./stepInterface";
import { ValueView } from "./ValueView";
import {
  decodeWorkflowInputDeclaration,
  defaultPlaceholder,
  formatInputValue,
  inputFieldPath,
  inputValueFileNames,
  runInputFields,
  runTriggerLabel,
  scheduledInputNote,
  workflowInputFields,
  type FileFieldKind,
  type RunInputField,
  type WorkflowInputField,
} from "./workflowInput";

interface WorkflowInputInspectorProps {
  /** Reads the run's input when the snapshot leaves it out (`getRunInput`). */
  api?: OperatorApi;
  workflow?: FlowInfoMsg;
  run?: RunSnapshotMsg;
  embedded?: boolean;
  definitionLabel?: string;
  /** The input draft Run and the schedule start with; makes the fields editable. */
  inputDraft?: InputDraft;
  /** The host's update stream is live; its return reads an unanswered input again. */
  streamLive?: boolean;
  onClose: () => void;
}

const INPUT_UNANSWERED = "We couldn't load the input. Try again in a moment.";

type InspectedInput =
  | {
      typeName: string;
      jsonSchema: JsonSchema;
      fields: WorkflowInputField[];
      values?: RunInputField[];
    }
  | { error: string };

function FieldDefaultLabel({ field }: { field: WorkflowInputField }) {
  const fieldDefault = field.default;
  return (
    <span data-default-kind={fieldDefault.kind}>
      {fieldDefault.kind === "required" ? (
        <span className="text-[9px] text-amber uppercase">Required</span>
      ) : (
        <code className="font-mono text-[10px] text-muted [overflow-wrap:anywhere]">
          {fieldDefault.kind === "value"
            ? `default ${formatInputValue(fieldDefault.value)}`
            : "default computed per run"}
        </code>
      )}
    </span>
  );
}

type RunInputRead =
  | { status: "snapshot" | "ready"; input: RunInputMsg | null }
  | { status: "loading" }
  | { status: "failed"; error: string };

/**
 * The run's input: from its snapshot, or else read once from the host's
 * `getRunInput` while this panel is open (one request per opened run). A run's input never
 * changes, so once read it stays when the host replaces its `api`.
 */
function useRunInput(
  api: OperatorApi | undefined,
  run: RunSnapshotMsg | undefined,
  streamLive: boolean,
): RunInputRead {
  const runId = run?.summary?.runId;
  const fromSnapshot = run?.input;
  const load = useCallback(
    (signal: AbortSignal) => api!.getRunInput!(runId!, signal),
    [api, runId],
  );
  const lazy = Boolean(run && !fromSnapshot && api?.getRunInput && runId);
  const result = useRead(lazy ? load : undefined, { subject: runId });
  const unanswered = result.error !== undefined && api?.isUnanswered?.(result.cause) === true;
  useReadOnReturn(streamLive, unanswered, result.refresh);
  if (!lazy) return { status: "snapshot", input: fromSnapshot ?? null };
  if (result.value !== undefined) return { status: "ready", input: result.value };
  if (result.error !== undefined)
    return { status: "failed", error: unanswered ? INPUT_UNANSWERED : result.error };
  return { status: "loading" };
}

/** The run input declaration, and for a run the values it started with. */
export function WorkflowInputInspector({
  api,
  workflow,
  run,
  embedded = false,
  definitionLabel = "Current definition",
  inputDraft,
  streamLive = true,
  onClose,
}: WorkflowInputInspectorProps) {
  const rawDeclaration = run
    ? run.topology?.inputDeclarationJson
    : workflow?.inputDeclarationJson;
  const runInputRead = useRunInput(api, run, streamLive);
  const runInput = "input" in runInputRead ? runInputRead.input : null;
  const inspected = useMemo<InspectedInput>(() => {
    try {
      const declaration = decodeWorkflowInputDeclaration(rawDeclaration ?? "");
      if (!declaration) return { error: "This workflow declares no input." };
      return {
        typeName: declaration.typeName,
        jsonSchema: declaration.jsonSchema,
        fields: workflowInputFields(declaration),
        values: runInput ? runInputFields(declaration, runInput) : undefined,
      };
    } catch (error: unknown) {
      return {
        error: error instanceof Error ? error.message : "Input declaration unavailable",
      };
    }
  }, [rawDeclaration, runInput]);
  const triggeredBy = run?.summary?.triggeredBy;
  const cron = run ? "" : (workflow?.cron ?? "");
  const scheduleNote = run || !workflow ? undefined : scheduledInputNote(workflow);
  const panelLayout = embedded
    ? "relative h-full w-full"
    : "fixed right-0 bottom-0 top-[58px] h-auto w-[min(var(--workspace-inspector-width),100vw)] shadow-[-20px_0_50px_var(--color-shadow-0)] max-[700px]:w-screen min-[1001px]:static min-[1001px]:z-auto min-[1001px]:h-full min-[1001px]:w-auto min-[1001px]:shadow-none";
  return (
    <aside
      className={`inspector ${run ? "inspector-run" : "inspector-declaration"} z-30 flex min-h-0 min-w-0 flex-col overflow-hidden border-l border-line bg-panel ${panelLayout}`}
      aria-label={run ? "Run input" : "Workflow input declaration"}
    >
      <header className="flex shrink-0 items-start justify-between gap-3 border-b border-line px-5 pt-[19px] pb-3.5">
        <div className="min-w-0 flex-1">
          <span className="eyebrow flex items-center gap-1.5 font-mono text-[9px] tracking-[.16em] text-amber uppercase">
            {capText(
              <>
                <SlidersHorizontal aria-hidden="true" className="size-3.5" strokeWidth={1.8} />
                Input · {run ? "Run" : definitionLabel}
              </>,
            )}
          </span>
          <h2 className="mt-1 mb-0 min-w-0 text-lg [overflow-wrap:anywhere]">
            {"typeName" in inspected ? inspected.typeName : "Run input"}
          </h2>
          {run && triggeredBy && (
            <p className="mt-1 mb-0 text-[11px] text-secondary" data-run-trigger={triggeredBy}>
              {runTriggerLabel(triggeredBy)}
            </p>
          )}
          {cron && (
            <p className="mt-1 mb-0 text-[11px] text-secondary" data-cron={cron}>
              {scheduleNote}.
            </p>
          )}
        </div>
        <button
          type="button"
          className="icon-button grid size-[30px] shrink-0 cursor-pointer place-items-center rounded border border-line bg-panel p-0 text-secondary hover:text-ink focus-visible:outline-2 focus-visible:outline-acid"
          onClick={onClose}
          aria-label="Close"
        >
          <X aria-hidden="true" className="size-4" strokeWidth={1.8} />
        </button>
      </header>
      <div className="inspector-body grid min-h-0 flex-1 content-start gap-4 overflow-auto p-5">
        {"error" in inspected ? (
          <p role="alert" className="m-0 text-[11px] text-danger [overflow-wrap:anywhere]">
            {inspected.error}
          </p>
        ) : (
          <>
            {inspected.values && (
              <section aria-label="Run values" className="min-w-0">
                <h3 className="inspector-section-title">Values used by this run</h3>
                <ul className="m-0 grid list-none gap-3 p-0">
                  {inspected.values.map((field) => (
                    <li
                      key={field.name}
                      className="min-w-0 text-[11px]"
                      data-value-source={field.source}
                    >
                      <div className="flex items-baseline gap-2">
                        <strong className="font-semibold">{field.name}</strong>
                        {(field.source === "default" || field.source === "computed") && (
                          <span className="text-[10px] text-muted italic">default</span>
                        )}
                      </div>
                      {field.source === "unrecorded" ? (
                        <p className="m-0 text-muted">
                          Excluded from serialization, so the run did not record it.
                        </p>
                      ) : field.source === "computed" ? (
                        <p className="m-0 text-muted">
                          Computed when the run started; the value was not recorded.
                        </p>
                      ) : (
                        // A value the run took from its default reads quieter than one supplied.
                        <div className={field.source === "default" ? "opacity-55" : undefined}>
                          <ValueView value={field.value} jsonOnly />
                        </div>
                      )}
                    </li>
                  ))}
                </ul>
                {runInput?.redacted && (
                  <p className="mt-3 mb-0 text-[10px] text-muted" data-run-values="redacted">
                    Secret values are redacted.
                  </p>
                )}
              </section>
            )}
            {run && runInputRead.status === "loading" && (
              <p role="status" className="m-0 text-[11px] text-muted">
                Loading input values…
              </p>
            )}
            {run && runInputRead.status === "failed" && (
              <p
                role="alert"
                className="m-0 text-[11px] text-danger [overflow-wrap:anywhere]"
                data-run-values="failed"
              >
                {runInputRead.error}
              </p>
            )}
            {run && "input" in runInputRead && !inspected.values && (
              <p className="m-0 text-[11px] text-muted" data-run-values="unavailable">
                Input values are unavailable for this run.
              </p>
            )}
            {/* Fields and schema describe the definition; a run shows only its values. */}
            {!run && (
              <>
                <section aria-label="Input fields" className="min-w-0">
                  <h3 className="inspector-section-title">Fields</h3>
                  {inputDraft && !run ? (
                    <InputFieldList fields={inspected.fields} draft={inputDraft} />
                  ) : (
                    <FieldList fields={inspected.fields} />
                  )}
                </section>
                <section aria-label="Input schema" className="min-w-0">
                  <h3 className="inspector-section-title">Schema</h3>
                  <DeclaredSchema label={inspected.typeName} schema={inspected.jsonSchema} />
                </section>
              </>
            )}
          </>
        )}
      </div>
    </aside>
  );
}

/**
 * The run input form's editable fields over an input draft. The machine send form
 * reuses it for event payloads, so File fields upload the same way.
 */
export function InputFieldList({
  fields,
  draft,
}: {
  fields: WorkflowInputField[];
  draft: InputDraft;
}) {
  const editor = useInputFieldEditor(draft);
  return <FieldList fields={fields} editor={editor} />;
}

/**
 * Each declared field; with an editor, a box to set the value Run and the schedule use.
 * A field that takes a model lists the model's fields under it, so each one is set on
 * its own; leaving them all empty leaves the field out.
 */
function FieldList({
  fields,
  editor,
  nested = false,
}: {
  fields: WorkflowInputField[];
  editor?: InputFieldEditor;
  nested?: boolean;
}) {
  return (
    <>
      {!nested && editor?.error && (
        <p role="alert" className="m-0 mb-2 text-[11px] text-danger">
          {editor.error}
        </p>
      )}
      <ul className="m-0 grid list-none gap-3 p-0">
        {fields.map((field) => (
          <li key={field.name} className="min-w-0 text-[11px]">
            <div className="flex flex-wrap items-baseline gap-x-2 gap-y-1">
              <strong className="font-semibold">{field.name}</strong>
              <code className="font-mono text-[10px] text-muted">{field.typeLabel}</code>
              <span className="ml-auto">
                <FieldDefaultLabel field={field} />
              </span>
            </div>
            {editor && field.file && (
              <FileFieldInput field={field} kind={field.file} editor={editor} />
            )}
            {editor && !field.file && !field.model && (
              <input
                type="text"
                aria-label={`${inputFieldPath(field).join(".")} value`}
                className={`mt-1.5 w-full rounded border bg-panel px-2 py-1.5 font-mono text-[11px] text-ink outline-none focus:border-acid ${editor.invalid(field) ? "border-danger" : "border-line"}`}
                value={editor.text(field)}
                placeholder={defaultPlaceholder(field)}
                disabled={editor.error !== undefined}
                aria-invalid={editor.invalid(field) || undefined}
                onChange={(event) => editor.update(field, event.target.value)}
              />
            )}
            {field.description && (
              <div className="mt-1 text-secondary">
                <Markdown>{field.description}</Markdown>
              </div>
            )}
            {field.model && (
              <div
                role="group"
                aria-label={`${inputFieldPath(field).join(".")} fields`}
                className="mt-2 border-l border-line pl-3"
                data-model-field={field.name}
              >
                <FieldList fields={field.model.fields} editor={editor} nested />
                {editor && field.default.kind !== "required" && (
                  <p className="m-0 mt-2 text-[10px] text-muted">
                    Leave every field empty to use the default.
                  </p>
                )}
              </div>
            )}
          </li>
        ))}
      </ul>
    </>
  );
}

function formatFileSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

/**
 * A native file picker for an `ava.File` or `list[ava.File]` field. Picked files
 * upload right away; Run and the schedule then refer to the staged copies.
 */
function FileFieldInput({
  field,
  kind,
  editor,
}: {
  field: WorkflowInputField;
  kind: FileFieldKind;
  editor: InputFieldEditor;
}) {
  const { pickFiles, clearFiles } = editor.draft;
  const picked = editor.draft.files[field.name];
  const list = kind === "list";
  const editable = pickFiles !== undefined && editor.error === undefined;
  // Files the draft already refers to, such as the schedule's input.
  const existing = picked ? undefined : inputValueFileNames(editor.value(field));
  const rows: { name: string; detail?: string }[] =
    picked?.status === "staged"
      ? picked.files.map((file) => ({
          name: file.name,
          detail: formatFileSize(file.sizeBytes),
        }))
      : (picked?.names ?? existing ?? []).map((name) => ({ name }));
  return (
    <div className="mt-1.5 grid gap-1.5" data-file-field={kind}>
      <div className="flex items-center gap-2">
        <label
          className={`inline-flex items-center gap-1.5 rounded border border-line px-2 py-1 text-[10px] text-ink ${editable ? "cursor-pointer hover:border-acid focus-within:outline-2 focus-within:outline-acid" : "cursor-not-allowed opacity-55"}`}
        >
          <Paperclip aria-hidden="true" className="size-3" strokeWidth={1.8} />
          <span aria-hidden="true">{list ? "Choose files" : "Choose file"}</span>
          <input
            type="file"
            className="sr-only"
            aria-label={`${field.name} ${list ? "files" : "file"}`}
            multiple={list}
            disabled={!editable}
            onChange={(event) => {
              const chosen = Array.from(event.target.files ?? []);
              // Let the same file be picked again after Clear.
              event.target.value = "";
              if (chosen.length > 0) pickFiles?.(field.name, kind, chosen);
            }}
          />
        </label>
        {editable && (picked !== undefined || existing !== undefined) && (
          <button
            type="button"
            className="cursor-pointer border-0 bg-transparent p-0 text-[10px] text-secondary underline underline-offset-2 hover:text-ink"
            aria-label={`Clear ${field.name}`}
            onClick={() => clearFiles(field.name)}
          >
            Clear
          </button>
        )}
        {picked?.status === "staging" && (
          <span role="status" className="inline-flex items-center gap-1 text-[10px] text-muted">
            {capText(
              <>
                <LoaderCircle
                  aria-hidden="true"
                  className="size-3 animate-spin motion-reduce:animate-none"
                />
                Uploading…
              </>,
            )}
          </span>
        )}
      </div>
      {!pickFiles && (
        <p className="m-0 text-[10px] text-muted" data-file-input="unavailable">
          This host cannot upload files, so this field keeps its current value.
        </p>
      )}
      {rows.length > 0 ? (
        <ul
          aria-label={`${field.name} ${list ? "files" : "file"} chosen`}
          className="m-0 grid list-none gap-1 p-0"
          data-file-status={picked?.status ?? "current"}
        >
          {rows.map((row, index) => (
            <li
              key={`${row.name}-${index}`}
              className="flex min-w-0 items-baseline gap-2 rounded bg-canvas px-2 py-1 font-mono text-[10px]"
            >
              <span className="min-w-0 flex-1 truncate text-ink" title={row.name}>
                {row.name}
              </span>
              {row.detail && <span className="shrink-0 text-muted">{row.detail}</span>}
            </li>
          ))}
        </ul>
      ) : (
        <p className="m-0 text-[10px] text-muted">
          {field.default.kind === "required"
            ? "No file chosen"
            : "No file chosen; uses the default"}
        </p>
      )}
      {picked?.status === "failed" && (
        <p role="alert" className="m-0 text-[10px] text-danger [overflow-wrap:anywhere]">
          {picked.error}
        </p>
      )}
    </div>
  );
}
