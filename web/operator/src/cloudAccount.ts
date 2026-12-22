import {
  CloudAccountStateV2,
  CloudSignInStatusV2,
  type CloudAccountV2,
  type CloudSignInV2,
} from "./generated/operator";

/** The operator's cloud account; `not_available` means that no plug-in is installed. */
export interface CloudAccount {
  state: "not_available" | "signed_out" | "signed_in";
  /** The organization's name, when signed in and known. */
  organization?: string;
}

export interface CloudSignIn {
  signInId: string;
  /** The page to open in a browser on the operator's machine. */
  authorizationUrl: string;
  status: "waiting" | "signed_in" | "failed";
  error?: string;
}

export interface CloudProject {
  projectId: string;
  name: string;
}

/** A local project and the cloud project it is linked to, if any. */
export interface CloudLink {
  project: string;
  cloudProjectId?: string;
  /** Why the link cannot be read; then it is not known whether there is one. */
  error?: string;
}

export function cloudAccountFrom(message: CloudAccountV2): CloudAccount {
  switch (message.state) {
    case CloudAccountStateV2.NOT_AVAILABLE:
      return { state: "not_available" };
    case CloudAccountStateV2.SIGNED_OUT:
      return { state: "signed_out" };
    case CloudAccountStateV2.SIGNED_IN:
      return { state: "signed_in", organization: message.organization };
    default:
      throw new Error("The operator sent an unknown cloud account state");
  }
}

export function cloudSignInFrom(message: CloudSignInV2): CloudSignIn {
  const { signInId, authorizationUrl, error } = message;
  switch (message.status) {
    case CloudSignInStatusV2.WAITING:
      return { signInId, authorizationUrl, status: "waiting" };
    case CloudSignInStatusV2.SIGNED_IN:
      return { signInId, authorizationUrl, status: "signed_in" };
    case CloudSignInStatusV2.FAILED:
      return { signInId, authorizationUrl, status: "failed", error };
    default:
      throw new Error("The operator sent an unknown sign-in status");
  }
}
