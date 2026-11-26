// The core API objects. Every model keeps fields the API adds later (index signature).

/** An immutable version of a document. `sizeBytes` is a decimal string (64-bit). */
export interface DocumentVersion {
  id: string;
  versionNumber: number;
  operation?: string;
  mimeType: string;
  sizeBytes: string;
  sha256?: string;
  validationState?: string;
  createdAt: string;
  [key: string]: unknown;
}

/** A stored document. */
export interface Document {
  id: string;
  title: string;
  classification?: string;
  lifecycleState: "READY" | (string & {});
  environment?: "test" | "live" | (string & {});
  currentVersion: DocumentVersion | null;
  createdAt: string;
  updatedAt: string;
  [key: string]: unknown;
}

/** The answer to an upload: the document and whether this call created it (false for a replay). */
export interface DocumentCreated {
  document: Document;
  created: boolean;
  [key: string]: unknown;
}

export interface DocumentVersionDetail {
  [key: string]: unknown;
}

/** A resumable upload (`POST /uploads`). Every part is `partSizeBytes` long except the last. */
export interface Upload {
  uploadId: string;
  status: "uploading" | "processing" | "completed" | "failed" | "cancelled" | "expired" | (string & {});
  filename: string;
  title?: string;
  contentType: string;
  sizeBytes: number;
  sha256?: string | null;
  partSizeBytes: number;
  partCount: number;
  receivedParts: number[];
  receivedBytes?: number;
  documentId?: string | null;
  versionId?: string | null;
  error?: { code?: string; message?: string; [key: string]: unknown } | null;
  createdAt?: string;
  expiresAt: string;
  [key: string]: unknown;
}

/** Operation states. `completed`, `failed` and `cancelled` are final. */
export type OperationState = "waiting" | "queued" | "leased" | "running" | "completed" | "failed" | "cancelled" | (string & {});

/** A document operation as the API returns it. */
export interface OperationData {
  /** `WF-JOB-...` */
  id: string;
  toolId: string;
  state: OperationState;
  documentId: string | null;
  inputVersionId: string | null;
  /** Set when completed: the same document (a new version) for same-format PDF tools, a new document otherwise. */
  outputDocumentId?: string;
  outputVersionId?: string;
  /** `version` (the input document's next version) or `artifact` (a new document). */
  outputKind?: "version" | "artifact" | (string & {});
  parameters: Record<string, unknown>;
  result: Record<string, unknown>;
  errorCode?: string;
  errorMessage?: string;
  createdAt: string;
  startedAt?: string;
  completedAt?: string;
  /** True when an identical earlier result was reused. */
  reused?: boolean;
  inputs?: Array<{ documentId: string; versionId?: string }>;
  [key: string]: unknown;
}

/** One output of an operation as `GET /document-operations/{id}/outputs` lists it. */
export interface OutputData {
  index: number;
  documentId: string | null;
  versionId: string | null;
  name: string;
  mimeType: string;
  sizeBytes: number;
  [key: string]: unknown;
}

/** One output file of a tool run. */
export interface Output {
  /** 0 is the whole output; 1..N are the files inside a multi-file (ZIP) output. */
  index: number;
  /** Null for a part of a ZIP output that has not been stored as its own document. */
  documentId: string | null;
  versionId: string | null;
  filename: string;
  contentType: string;
  sizeBytes: number;
}

/** What a run cost, when the API reports it. */
export interface Usage {
  requestUnits?: number;
  credits?: number;
}

export interface WorkflowNode {
  id: string;
  type: "action" | "completion" | "wait" | "approval" | "branch" | (string & {});
  action?: string;
  configuration?: Record<string, unknown>;
  input?: Record<string, string>;
  output?: Record<string, string>;
}

export interface WorkflowGraph {
  schemaVersion: string;
  startNodeId: string;
  nodes: WorkflowNode[];
  edges: Array<{ from: string; to: string; condition?: unknown; mappings?: Array<{ from: string; to: string }> }>;
}

export interface Workflow {
  id: string;
  name: string;
  description?: string;
  status: "DRAFT" | "PUBLISHED" | (string & {});
  environment?: string;
  trigger?: Record<string, unknown> | null;
  graph: WorkflowGraph;
  currentVersion: number;
  createdAt: string;
  updatedAt: string;
  publishedAt?: string;
  [key: string]: unknown;
}

export interface WorkflowValidation {
  valid: boolean;
  topologicalOrder?: string[];
  errors: Array<{ code: string; path?: string; message: string }>;
  [key: string]: unknown;
}

/** Run states. `SUCCEEDED`, `FAILED` and `CANCELLED` are final. */
export type WorkflowRunState = "PENDING" | "RUNNING" | "WAITING" | "SUCCEEDED" | "FAILED" | "CANCELLED" | (string & {});

export interface WorkflowStepRun {
  id: string;
  nodeId: string;
  nodeType: string;
  action?: string;
  state: string;
  attempt: number;
  input: Record<string, unknown>;
  output: Record<string, unknown>;
  error: Record<string, unknown>;
  startedAt?: string;
  completedAt?: string;
  [key: string]: unknown;
}

export interface WorkflowRun {
  id: string;
  workflowId: string;
  workflowVersionId: string;
  state: WorkflowRunState;
  input: Record<string, unknown>;
  output: Record<string, unknown>;
  error: { code?: string; message?: string; [key: string]: unknown };
  idempotencyKey: string;
  steps: WorkflowStepRun[] | null;
  createdAt: string;
  startedAt?: string;
  completedAt?: string;
  cancelledAt?: string;
  [key: string]: unknown;
}

/** The price of a run (`POST /quote`). */
export interface Quote {
  kind: "operation" | "chain" | (string & {});
  operation: string;
  requestUnits: number;
  credits: number;
  steps: Array<{ id: string; toolId: string; pages?: number | null; requestUnits: number; credits: number; pricing: "flat" | "pages" | (string & {}) }>;
  transfers: { upload: { operation: string; requestUnits: number }; download: { operation: string; requestUnits: number } };
  withTransfers: { requestUnits: number; credits: number };
  ocrCreditRule?: { baseCredits?: number; includedPages?: number; extraPageFactor?: number } | null;
  notes: string[];
  [key: string]: unknown;
}
