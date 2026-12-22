import {
  CloudAccountStateV2,
  CloudDeployStatusV2,
  CloudDeployStepV2,
  CloudSignInStatusV2,
  type CloudAccountV2,
  type CloudDeploymentV2,
  type CloudDeployPreviewV2,
  type CloudDeployV2,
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

/** What a deploy of a local project would do. Env variables are named, never read. */
export interface CloudDeployPreview {
  projectName: string;
  /** Undefined when the deploy creates the cloud project. */
  projectId?: string;
  flows: string[];
  /** Declared names without a value in the cloud; undefined when the person may not see that. */
  missingEnv?: string[];
  /** Schedules that are off now and on after the deploy. */
  startingSchedules: { flow: string; cron: string }[];
}

export interface CloudDeployment {
  deploymentId: string;
  projectName: string;
  /** Unix seconds. */
  createdAt: number;
  /** The project's page in the cloud, when it has one. */
  url?: string;
}

export interface CloudDeploy {
  deployId: string;
  status: "running" | "succeeded" | "failed";
  /** Where a running deploy is, or a failed one stopped. */
  step: "checking" | "building" | "uploading" | "finishing";
  error?: string;
  /** Set when it succeeded. */
  deployment?: CloudDeployment;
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

export function cloudDeployPreviewFrom(message: CloudDeployPreviewV2): CloudDeployPreview {
  const { projectName, projectId, flows, startingSchedules } = message;
  return {
    projectName,
    projectId,
    flows,
    missingEnv: message.envKnown ? message.missingEnv : undefined,
    startingSchedules,
  };
}

export function cloudDeploymentFrom(message: CloudDeploymentV2): CloudDeployment {
  const { deploymentId, project, createdAt, url } = message;
  if (!project) throw new Error("The operator sent a deployment without its project");
  return { deploymentId, projectName: project.name, createdAt, url };
}

const DEPLOY_STATUSES = {
  [CloudDeployStatusV2.RUNNING]: "running",
  [CloudDeployStatusV2.SUCCEEDED]: "succeeded",
  [CloudDeployStatusV2.FAILED]: "failed",
} as const;
const DEPLOY_STEPS = {
  [CloudDeployStepV2.CHECKING]: "checking",
  [CloudDeployStepV2.BUILDING]: "building",
  [CloudDeployStepV2.UPLOADING]: "uploading",
  [CloudDeployStepV2.FINISHING]: "finishing",
} as const;

export function cloudDeployFrom(message: CloudDeployV2): CloudDeploy {
  const { deployId, status, step, error, deployment } = message;
  if (
    status === CloudDeployStatusV2.UNSPECIFIED ||
    step === CloudDeployStepV2.UNSPECIFIED
  )
    throw new Error("The operator sent an unknown deploy state");
  return {
    deployId,
    status: DEPLOY_STATUSES[status],
    step: DEPLOY_STEPS[step],
    error,
    deployment: deployment && cloudDeploymentFrom(deployment),
  };
}
