import type { OperationData } from "../models.js";

/** The base of every error this SDK raises. */
export class WellfriendError extends Error {
  constructor(message: string, options?: { cause?: unknown }) {
    super(message, options);
    this.name = new.target.name;
  }
}

export interface APIErrorInit {
  status: number;
  code: string;
  message: string;
  referenceId?: string;
  details?: Record<string, unknown> | undefined;
  headers?: Headers | undefined;
  retryable?: boolean;
}

/** The API answered with an error. `message` is the API's message plus its reference id. */
export class APIError extends WellfriendError {
  /** HTTP status. */
  readonly status: number;
  /** The API's error code, for example `OPERATION_INPUT_INVALID`. */
  readonly code: string;
  /** Quote this to Support. */
  readonly referenceId: string;
  /** Machine-readable details, when the API sends them. */
  readonly details: Record<string, unknown> | undefined;
  /** The response headers. */
  readonly headers: Headers;
  /** Whether the API marked the error as worth retrying. */
  readonly retryable: boolean;

  constructor(init: APIErrorInit) {
    super(init.referenceId ? `${init.message} (reference ${init.referenceId})` : init.message);
    this.status = init.status;
    this.code = init.code;
    this.referenceId = init.referenceId ?? "";
    this.details = init.details;
    this.headers = init.headers ?? new Headers();
    this.retryable = init.retryable ?? false;
  }
}

/** 400: the request was malformed. */
export class BadRequestError extends APIError {}
/** 422, or 400 with an `*_INVALID` code: a value in the request is not acceptable. */
export class ValidationError extends BadRequestError {}
/** 401: the API key is missing, wrong or revoked. */
export class AuthenticationError extends APIError {}
/** 403: the key may not do this. */
export class PermissionDeniedError extends APIError {}
/** 404 */
export class NotFoundError extends APIError {}
/** 409 */
export class ConflictError extends APIError {}
/** 429: slow down. `retryAfter` is the wait in seconds the API asked for. */
export class RateLimitError extends APIError {
  readonly retryAfter: number | undefined;
  constructor(init: APIErrorInit & { retryAfter?: number | undefined }) {
    super(init);
    this.retryAfter = init.retryAfter;
  }
}
/** 5xx (including 520-524) */
export class ServerError extends APIError {}

/** The API could not be reached (DNS, TCP, TLS, or a dropped connection). `cause` holds the network error. */
export class ConnectionError extends WellfriendError {
  constructor(message = "The Wellfriend API could not be reached.", options?: { cause?: unknown }) {
    super(message, options);
  }
}

/** A request exceeded its timeout (connect, response headers, or an idle read). */
export class TimeoutError extends WellfriendError {
  constructor(message = "The request timed out.", options?: { cause?: unknown }) {
    super(message, options);
  }
}

/** An operation or workflow run ended failed or cancelled. */
export class OperationFailedError extends WellfriendError {
  readonly code: string;
  readonly operation: OperationData | undefined;
  readonly runId: string | undefined;
  constructor(init: { code: string; message: string; operation?: OperationData | undefined; runId?: string | undefined }) {
    super(`${init.message} (${init.code})`);
    this.code = init.code;
    this.operation = init.operation;
    this.runId = init.runId;
  }
}

/** Waiting for an operation or run took longer than the wait limit. Resume with `id`. */
export class WaitTimeoutError extends WellfriendError {
  /** The operation id (`WF-JOB-...`) or workflow run id (`wfrun_...`) to resume waiting on. */
  readonly id: string;
  constructor(id: string, seconds: number) {
    super(`Still running after ${Math.round(seconds)} s. Resume waiting with the id ${id}.`);
    this.id = id;
  }
}

/** A webhook delivery failed signature or timestamp verification. */
export class WebhookVerificationError extends WellfriendError {}

const parseRetryAfter = (value: string | null, now = Date.now()): number | undefined => {
  if (!value) return undefined;
  const text = value.trim();
  if (/^\d+(\.\d+)?$/.test(text)) return Number(text);
  const at = Date.parse(text);
  return Number.isFinite(at) ? Math.max(0, (at - now) / 1000) : undefined;
};

/** Seconds from a Retry-After header (delay or HTTP date). @internal */
export const retryAfterSeconds = parseRetryAfter;

/** Builds the typed error for an error response. @internal */
export function errorFromResponse(status: number, headers: Headers, body: unknown): APIError {
  const envelope = (body && typeof body === "object" ? (body as Record<string, unknown>).error : undefined) as Record<string, unknown> | undefined;
  let code = typeof envelope?.code === "string" ? envelope.code : "";
  let message = typeof envelope?.message === "string" ? envelope.message : "";
  let details = envelope?.details && typeof envelope.details === "object" ? (envelope.details as Record<string, unknown>) : undefined;
  // A few routes answer a validation result ({ valid: false, errors: [...] }) instead of the error envelope.
  if (!envelope && body && typeof body === "object" && Array.isArray((body as Record<string, unknown>).errors)) {
    const errors = (body as { errors: Array<Record<string, unknown>> }).errors;
    code = typeof errors[0]?.code === "string" ? errors[0].code : "VALIDATION_FAILED";
    message = errors.map((error) => `${error.path ? `${String(error.path)}: ` : ""}${String(error.message ?? error.code ?? "")}`).join("; ");
    details = body as Record<string, unknown>;
  }
  if (!code) code = `HTTP_${status}`;
  if (!message) message = typeof body === "string" && body.trim() ? body.trim().slice(0, 300) : `The API answered HTTP ${status}.`;
  const referenceId = (typeof envelope?.referenceId === "string" && envelope.referenceId) || headers.get("x-wellfriend-reference-id") || "";
  const init: APIErrorInit = { status, code, message, referenceId, details, headers, retryable: envelope?.retryable === true };
  if (status === 400) return /_INVALID$/.test(code) ? new ValidationError(init) : new BadRequestError(init);
  if (status === 422) return new ValidationError(init);
  if (status === 401) return new AuthenticationError(init);
  if (status === 403) return new PermissionDeniedError(init);
  if (status === 404) return new NotFoundError(init);
  if (status === 409) return new ConflictError(init);
  if (status === 429) {
    const fromDetails = typeof details?.retryAfterSeconds === "number" ? details.retryAfterSeconds : undefined;
    return new RateLimitError({ ...init, retryAfter: parseRetryAfter(headers.get("retry-after")) ?? fromDetails });
  }
  if (status >= 500) return new ServerError(init);
  return new APIError(init);
}
