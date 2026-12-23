import { GrpcWebOperatorApi, OperatorUi } from "@avalanche-run/operator-ui";
import { useState } from "react";

import { CloudProvider, useCloudAccount } from "./cloud";
import { avalancheDiamond, HOSTING_GUIDE } from "./brand";
import { OperatorApiContext } from "./DeployButton";
import { LocalFrame } from "./LocalFrame";
import { useAddressPages } from "./useAddressPages";

interface LocalOperatorShellProps {
  operatorPort?: string;
}

export function LocalOperatorShell({ operatorPort = "7433" }: LocalOperatorShellProps) {
  const [api] = useState(() => new GrpcWebOperatorApi());
  const pages = useAddressPages(api);
  const cloud = useCloudAccount(api);
  const host = {
    api,
    presentation: {
      brandImageUrl: avalancheDiamond,
      rootLabel: "Local operator",
      unavailableDescription: `No operator process found at port ${operatorPort}`,
      disconnectedDescription:
        "The operator does not answer. Start it again and this page reconnects by itself.",
      workflowReloadDescription: "Flow change detected. Scanning...",
      hostingLink: { label: "Host on Avalanche Cloud", href: HOSTING_GUIDE },
      // The local operator offers no built-in integration yet: its catalog is coming soon.
      integrationsCatalogComingSoon: true,
    },
  };

  return (
    <CloudProvider cloud={cloud}>
      <OperatorApiContext value={api}>
        <OperatorUi host={host} pages={pages} frame={LocalFrame} />
      </OperatorApiContext>
    </CloudProvider>
  );
}
