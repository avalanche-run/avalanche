import type { CloudAccount, CloudProject } from "@avalanche-run/operator-ui";
import { X } from "lucide-react";
import { useEffect, useRef, useState, type FormEvent, type ReactNode } from "react";

import { failureText, useCloud } from "./cloud";

const INSTALL = "uv add --dev trampoline-delta";
const GUIDE = "https://docs.avalanche.run/run/cloud/overview";

/** A modal box; Escape, the cross and a click beside it close it. */
export function Dialog({
  title,
  onClose,
  children,
}: {
  title: string;
  onClose: () => void;
  children: ReactNode;
}) {
  const box = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const shown = box.current;
    shown?.showModal();
    // The browser would start at the first control, which is the cross.
    shown?.querySelector<HTMLElement>(".shell-primary")?.focus();
    return () => shown?.close();
  }, []);
  return (
    <dialog
      ref={box}
      className="shell-dialog"
      aria-label={title}
      onCancel={(event) => {
        event.preventDefault();
        onClose();
      }}
      onClick={(event) => {
        if (event.target === box.current) onClose();
      }}
    >
      <div>
        <header>
          <h2>{title}</h2>
          <button
            type="button"
            className="shell-dialog-close"
            aria-label="Close"
            onClick={onClose}
          >
            <X aria-hidden="true" />
          </button>
        </header>
        {children}
      </div>
    </dialog>
  );
}

function SetUp() {
  return (
    <>
      <p>
        Connecting needs the Avalanche Cloud plug-in. Add it to your project, beside Avalanche,
        then start <code>ava dev</code> again:
      </p>
      <pre>
        <code>{INSTALL}</code>
      </pre>
      <p>
        Everything on this machine works without it.{" "}
        <a href={GUIDE} target="_blank" rel="noreferrer">
          About Avalanche Cloud
        </a>
      </p>
    </>
  );
}

function Waiting() {
  const { signIn, stopWaiting } = useCloud();
  return (
    <>
      <p role="status">
        Finish signing in in your browser.{" "}
        {signIn?.page && (
          <a href={signIn.page} target="_blank" rel="noreferrer noopener">
            Open the sign-in page
          </a>
        )}
      </p>
      <footer>
        <button type="button" onClick={stopWaiting}>
          Cancel
        </button>
      </footer>
    </>
  );
}

function Failure() {
  const { error } = useCloud();
  return error ? (
    <p role="alert" className="shell-dialog-error">
      {error}
    </p>
  ) : null;
}

/** Connect, how to install the plug-in, or the organization with sign out. */
export function AccountDialog({ onClose }: { onClose: () => void }) {
  const { account, signIn, connect, signOut } = useCloud();
  const state = account?.state;
  return (
    <Dialog title="Avalanche Cloud" onClose={onClose}>
      <Failure />
      {signIn ? (
        <Waiting />
      ) : state === "not_available" ? (
        <SetUp />
      ) : state === "signed_in" ? (
        <>
          <p>
            Connected to <strong>{account?.organization ?? "your organization"}</strong>. The{" "}
            <code>delta</code> command uses the same sign-in.
          </p>
          <footer>
            <button type="button" onClick={() => void signOut()}>
              Sign out
            </button>
            <button type="button" onClick={connect}>
              Switch organization
            </button>
          </footer>
        </>
      ) : (
        state === "signed_out" && (
          <>
            <p>
              Sign in to use the integrations catalog here, and to link and deploy your projects
              to Avalanche Cloud. Your flows keep running on this machine.
            </p>
            <footer>
              <button type="button" className="shell-primary" onClick={connect}>
                Connect
              </button>
            </footer>
          </>
        )
      )}
    </Dialog>
  );
}

const WELCOME_KEY = "avalanche.cloud-welcome-seen";

/** An account that answers within this time still counts as there with the page. */
const WITH_THE_PAGE_MS = 300;

/**
 * True until the welcome card has been answered in this browser. The card comes with the
 * page or, when the account answers later than that, not before the next visit: it must
 * not interrupt someone who already clicked.
 */
export function useWelcome(
  account: CloudAccount | undefined,
  pageShown: boolean,
): [boolean, () => void] {
  const [late, setLate] = useState(false);
  const answered = account !== undefined;
  useEffect(() => {
    if (answered || !pageShown) return;
    const timer = window.setTimeout(() => setLate(true), WITH_THE_PAGE_MS);
    return () => window.clearTimeout(timer);
  }, [answered, pageShown]);
  const offered = account?.state === "signed_out" || account?.state === "not_available";
  const [open, setOpen] = useState(() => {
    try {
      return window.localStorage.getItem(WELCOME_KEY) === null;
    } catch {
      // Storage may be disabled: a card that cannot be dismissed for good is not shown.
      return false;
    }
  });
  const dismiss = () => {
    setOpen(false);
    try {
      window.localStorage.setItem(WELCOME_KEY, "1");
    } catch {
      // It stays closed for this session.
    }
  };
  return [open && offered && !late, dismiss];
}

export function WelcomeDialog({
  onConnect,
  onClose,
}: {
  onConnect: () => void;
  onClose: () => void;
}) {
  return (
    <Dialog title="Welcome to Avalanche" onClose={onClose}>
      <p>
        Your flows run on this machine. Connect to Avalanche Cloud to use its integrations
        catalog here and to link your projects. You can do it later from the sidebar.
      </p>
      <footer className="shell-dialog-choices">
        <button type="button" className="shell-primary" onClick={onConnect}>
          Connect to Avalanche Cloud
        </button>
        <button type="button" onClick={onClose}>
          Continue locally
        </button>
      </footer>
    </Dialog>
  );
}

/** Choose the cloud project a local project is linked to, or see which it is. */
export function LinkDialog({
  project,
  onClose,
  onLinked = onClose,
}: {
  project: string;
  onClose: () => void;
  onLinked?: () => void;
}) {
  const { account, links, projects, link } = useCloud();
  const linkedId = links[project]?.cloudProjectId;
  const [listed, setListed] = useState<CloudProject[]>();
  const [chosen, setChosen] = useState<string>();
  const [error, setError] = useState<string>();
  const [linking, setLinking] = useState(false);
  const signedIn = account?.state === "signed_in";
  useEffect(() => {
    if (!signedIn) return;
    let current = true;
    projects().then(
      (list) => {
        if (current) setListed(list);
      },
      (failure: unknown) => {
        if (current) setError(failureText(failure));
      },
    );
    return () => {
      current = false;
    };
  }, [projects, signedIn]);
  const sameName = listed?.find((item) => item.name === project);
  const known = listed?.find((item) => item.projectId === linkedId);
  // Without a choice: the project it is linked to, else the one of its name, else a new one.
  const value = chosen ?? known?.projectId ?? sameName?.projectId ?? "";
  const submit = (event: FormEvent) => {
    event.preventDefault();
    setLinking(true);
    setError(undefined);
    link(project, value || undefined).then(onLinked, (failure: unknown) => {
      setLinking(false);
      setError(failureText(failure));
    });
  };
  return (
    <Dialog title={linkedId ? `${project} is linked` : `Link ${project}`} onClose={onClose}>
      {error && (
        <p role="alert" className="shell-dialog-error">
          {error}
        </p>
      )}
      {linkedId && (
        <p>
          Linked to <strong>{known?.name ?? linkedId}</strong>
          {listed && !known && ", which is not in the connected organization"}.
        </p>
      )}
      {!signedIn ? (
        <p>Connect to Avalanche Cloud to change the link.</p>
      ) : (
        listed && (
          <form onSubmit={submit}>
            <label>
              Cloud project
              <select
                value={value}
                disabled={linking}
                onChange={(event) => setChosen(event.target.value)}
              >
                {!sameName && <option value="">New project: {project}</option>}
                {listed.map((item) => (
                  <option key={item.projectId} value={item.projectId}>
                    {item.name}
                  </option>
                ))}
              </select>
            </label>
            <p>
              The link is written to <code>avalanche.toml</code>. Linking deploys nothing.
            </p>
            <footer>
              <button
                type="submit"
                className="shell-primary"
                disabled={linking || (linkedId !== undefined && value === linkedId)}
              >
                {linking ? "Linking…" : linkedId ? "Change link" : "Link"}
              </button>
            </footer>
          </form>
        )
      )}
      {signedIn && !listed && !error && <p role="status">Loading the cloud projects…</p>}
    </Dialog>
  );
}
