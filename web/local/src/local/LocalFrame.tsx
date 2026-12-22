import {
  useExplorerPinned,
  WorkspaceDivider,
  type OperatorUiFrameProps,
} from "@avalanche-run/operator-ui";
import { PanelLeft } from "lucide-react";
import { useEffect, useRef, useState, type CSSProperties } from "react";

import { useCloud } from "./cloud";
import { AccountDialog, LinkDialog, useWelcome, WelcomeDialog } from "./CloudDialog";
import { LocalBreadcrumb } from "./LocalBreadcrumb";
import { LocalSidebar } from "./LocalSidebar";
import "./shell.css";

const RAIL_WIDTH = 48;

/** The sidebar beside the page, with the breadcrumb and the Live dot above the page. */
export function LocalFrame(props: OperatorUiFrameProps) {
  const { connection, children } = props;
  const [pinned, setPinned] = useExplorerPinned();
  const [hovered, setHovered] = useState(false);
  const [width, setWidth] = useState(256);
  // Narrow windows only: the sidebar is a drawer over the page.
  const [drawerOpen, setDrawerOpen] = useState(false);
  const drawerToggle = useRef<HTMLButtonElement>(null);
  // The drawer comes before its button in the page, so Tab alone would not reach it.
  useEffect(() => {
    if (drawerOpen) document.querySelector<HTMLElement>("#local-sidebar button")?.focus();
  }, [drawerOpen]);
  const expanded = pinned || hovered || drawerOpen;
  const { account, connect } = useCloud();
  const [welcome, dismissWelcome] = useWelcome();
  const [accountOpen, setAccountOpen] = useState(false);
  const [linking, setLinking] = useState<string>();
  const canConnect = account?.state === "signed_out";
  /** Signed out, the first click already opens the sign-in page. */
  const openAccount = () => {
    if (canConnect) connect();
    setAccountOpen(true);
  };
  const widths = {
    "--shell-sidebar-width": `${expanded ? width : RAIL_WIDTH}px`,
    "--shell-column-width": `${pinned ? width : RAIL_WIDTH}px`,
  } as CSSProperties;

  return (
    <div
      className="local-shell"
      data-drawer-open={drawerOpen || undefined}
      style={widths}
      onKeyDown={(event) => {
        // A dialog over the drawer takes its own Escape.
        if (
          !drawerOpen ||
          event.key !== "Escape" ||
          (event.target as Element).closest("dialog")
        )
          return;
        setDrawerOpen(false);
        drawerToggle.current?.focus();
      }}
    >
      <LocalSidebar
        {...props}
        pinned={pinned}
        expanded={expanded}
        onHover={setHovered}
        onTogglePin={() => {
          setPinned(!pinned);
          setHovered(false);
        }}
        onNavigate={() => setDrawerOpen(false)}
        onOpenAccount={openAccount}
        onOpenLink={setLinking}
      />
      {pinned && (
        <WorkspaceDivider
          className="shell-divider"
          label="Resize sidebar"
          controls="local-sidebar"
          value={width}
          min={200}
          max={420}
          pointerDirection={1}
          onChange={setWidth}
        />
      )}
      <div className="shell-page">
        <header className="shell-top-bar">
          <button
            type="button"
            className="shell-drawer-toggle"
            ref={drawerToggle}
            aria-label={drawerOpen ? "Close sidebar" : "Open sidebar"}
            aria-controls="local-sidebar"
            aria-expanded={drawerOpen}
            onClick={() => setDrawerOpen(!drawerOpen)}
          >
            <PanelLeft aria-hidden="true" />
          </button>
          <LocalBreadcrumb {...props} />
          <div className="connection shell-connection" data-connection={connection}>
            <span aria-hidden="true" />
            {connection === "live" ? "Live" : connection}
          </div>
        </header>
        {children}
      </div>
      {welcome && (canConnect || account?.state === "not_available") && !accountOpen && (
        <WelcomeDialog
          onConnect={() => {
            dismissWelcome();
            openAccount();
          }}
          onClose={dismissWelcome}
        />
      )}
      {accountOpen && <AccountDialog onClose={() => setAccountOpen(false)} />}
      {linking !== undefined && (
        <LinkDialog project={linking} onClose={() => setLinking(undefined)} />
      )}
    </div>
  );
}
