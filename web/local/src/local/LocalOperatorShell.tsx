import { GrpcWebOperatorApi, OperatorUi } from "@avalanche-run/operator-ui";
import { useState } from "react";

import { CloudProvider, useCloudAccount } from "./cloud";
import { avalancheDiamond } from "./brand";
import { LocalFrame } from "./LocalFrame";
import { useAddressPages } from "./useAddressPages";

const HOSTING_GUIDE = "https://docs.avalanche.run/run/cloud/overview";

interface LocalOperatorShellProps {
  operatorPort?: string;
}

export function LocalOperatorShell({ operatorPort = "7433" }: LocalOperatorShellProps) {
  const pages = useAddressPages();
  const [api] = useState(() => new GrpcWebOperatorApi());
  const cloud = useCloudAccount(api);
  const signedIn = cloud.account?.state === "signed_in";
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
      integrationsAccount: signedIn ? (cloud.account?.organization ?? "") : undefined,
    },
  };

  return (
    <CloudProvider cloud={cloud}>
      <OperatorUi host={host} pages={pages} frame={LocalFrame} />
    </CloudProvider>
  );
}
