import type { Readable } from "node:stream";
import type { PagePromise } from "./pagination.js";
import type { BinaryResponse } from "./download.js";

/** A JSON object as the API returns it. */
export type JsonObject = { [key: string]: unknown };

/** The last, optional argument of every method. */
export interface RequestOptions {
  /** Overrides the automatically generated idempotency key of a write. The same key is reused for every retry. */
  idempotencyKey?: string;
  /** Per-request timeout in milliseconds (connect, response headers and each idle read). Default: the client's `timeout`. */
  timeout?: number;
  /** Retries for this request. Default: the client's `maxRetries`. */
  maxRetries?: number;
  /** Cancels the request (and any waiting) when aborted. */
  signal?: AbortSignal;
  /** Extra HTTP headers. */
  headers?: Record<string, string>;
}

/** A reference to a document already stored in Wellfriend. */
export interface DocumentRef {
  documentId: string;
  /** An immutable version; the document's current version when omitted. */
  versionId?: string;
}

/** Bytes or a stream with the filename that names them (the content type is detected from it). */
export interface NamedContent {
  data: Uint8Array | ArrayBuffer | Blob | Readable | ReadableStream<Uint8Array>;
  filename: string;
  /** Overrides the content type detected from the filename. */
  contentType?: string;
  /** The exact size in bytes, when `data` is a stream and you know it. */
  size?: number;
}

/** A local file with an explicit name or content type. */
export interface PathInput {
  path: string;
  filename?: string;
  contentType?: string;
}

/**
 * Anything a tool or upload accepts: a path, bytes, a `Blob`, a readable stream (a stream from
 * `fs.createReadStream` carries its own filename; any other stream needs `{ data, filename }`),
 * a stored document (`Document`, `{ documentId, versionId? }`, or a `doc_...` id).
 */
export type FileInput =
  | string
  | URL
  | Uint8Array
  | ArrayBuffer
  | Blob
  | Readable
  | ReadableStream<Uint8Array>
  | NamedContent
  | PathInput
  | DocumentRef
  | { id: string; currentVersion?: { id: string } | null }
  | { documentId: string | null; versionId?: string | null }
  | { readonly output: { documentId: string | null; versionId: string | null } };

/** How a generated method describes one HTTP call. @internal */
export interface RequestSpec {
  operationId: string;
  method: string;
  path: string;
  query?: object | undefined;
  body?: unknown;
  file?: FileInput;
  fileParams?: { filename?: string; title?: string; contentType?: string; sha256?: string } | undefined;
  idempotent?: boolean;
  bodyIdempotencyKey?: boolean;
  paginated?: boolean;
  /** False for the few routes that need no API key. */
  auth?: boolean;
  options?: RequestOptions | undefined;
}

/** The HTTP layer the generated namespaces call. @internal */
export interface Transport {
  request(spec: RequestSpec): Promise<unknown>;
  list<T>(spec: RequestSpec): PagePromise<T>;
  download(spec: RequestSpec): Promise<BinaryResponse>;
}
