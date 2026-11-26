import { createHash, randomUUID } from "node:crypto";
import { APIError, OperationFailedError, WaitTimeoutError } from "./errors.js";
import { bodySource, parseBody, sleep, type HttpClient } from "./http.js";
import type { FileSource } from "./files.js";
import type { RequestOptions } from "./types.js";
import type { Document, DocumentCreated, Upload } from "../models.js";

/** Progress of an upload, processing or download, for progress bars. */
export interface ProgressEvent {
  phase: "upload" | "process" | "download";
  /** Bytes moved so far (upload, download), or 0 while processing. */
  loaded: number;
  /** Total bytes, when known. */
  total?: number | undefined;
  /** The operation state while processing. */
  state?: string;
}

export interface UploadOptions extends RequestOptions {
  /** The document title (default: the filename). */
  title?: string;
  onProgress?: (event: ProgressEvent) => void;
}

/** The server accepts parts at most this far ahead of the lowest part it has not received. */
const PART_WINDOW = 16;
const PART_CONCURRENCY = 4;
const COMPLETE_ATTEMPTS = 3;

const sha256 = (bytes: Uint8Array) => createHash("sha256").update(bytes).digest("hex");

async function streamSha256(source: FileSource): Promise<string> {
  const hash = createHash("sha256");
  for await (const chunk of source.open()) hash.update(chunk as Buffer);
  return hash.digest("hex");
}

/**
 * Stores `source` as a document: one streamed request up to the direct limit (100 MiB),
 * the resumable part upload above it. Neither path holds the whole file in memory.
 */
export async function uploadSource(http: HttpClient, source: FileSource, options: UploadOptions = {}): Promise<Document> {
  const key = options.idempotencyKey ?? randomUUID();
  let loaded = 0;
  const progress = (bytes: number) => {
    loaded += bytes;
    options.onProgress?.({ phase: "upload", loaded, total: source.size });
  };
  if (source.size <= http.config.uploadThreshold) {
    const response = await http.send({
      method: "POST",
      path: "/documents",
      body: bodySource(source, (bytes) => progress(bytes)),
      headers: { "X-Wellfriend-Filename": source.filename, "X-Wellfriend-Title": options.title },
      retryable: true,
      idempotencyKey: key,
      options,
    });
    return ((await parseBody(response)) as DocumentCreated).document;
  }
  return resumableUpload(http, source, key, options, progress);
}

async function resumableUpload(http: HttpClient, source: FileSource, key: string, options: UploadOptions, progress: (bytes: number) => void): Promise<Document> {
  const digest = await streamSha256(source);
  const json = async <T>(method: string, path: string, body?: unknown, idempotencyKey?: string): Promise<T> =>
    (await parseBody(await http.send({ method, path, json: body, retryable: true, idempotencyKey, options }))) as T;
  let upload = await json<Upload>("POST", "/uploads", { filename: source.filename, contentType: source.contentType, sizeBytes: source.size, sha256: digest, ...(options.title ? { title: options.title } : {}) }, key);
  const uploadId = upload.uploadId;
  // A replayed create describes the upload as it was first created: read the parts it holds now.
  if (upload.status === "uploading") upload = await json<Upload>("GET", `/uploads/${encodeURIComponent(uploadId)}`);
  if (upload.status === "failed" || upload.status === "cancelled" || upload.status === "expired") throw uploadFailure(upload);
  if (upload.status === "uploading") {
    const received = new Set(upload.receivedParts ?? []);
    for (const index of received) progress(Math.min(upload.partSizeBytes, source.size - index * upload.partSizeBytes));
    let missing = Array.from({ length: upload.partCount }, (_, index) => index).filter((index) => !received.has(index));
    for (let attempt = 0; ; attempt++) {
      await sendParts(http, source, upload, missing, options, progress);
      try {
        const done = await json<DocumentCreated | Upload>("POST", `/uploads/${encodeURIComponent(uploadId)}/complete`, {}, `${key}:complete`);
        if ((done as DocumentCreated).document) return (done as DocumentCreated).document;
        upload = done as Upload;
        break;
      } catch (error) {
        const parts = error instanceof APIError && error.code === "UPLOAD_INCOMPLETE" && Array.isArray(error.details?.missingParts) ? (error.details.missingParts as number[]) : [];
        if (!parts.length || attempt >= COMPLETE_ATTEMPTS) throw error;
        missing = parts;
      }
    }
  }
  if (upload.status === "completed" && !upload.documentId) {
    const done = await json<DocumentCreated | Upload>("POST", `/uploads/${encodeURIComponent(uploadId)}/complete`, {}, `${key}:complete`);
    if ((done as DocumentCreated).document) return (done as DocumentCreated).document;
    upload = done as Upload;
  }
  // Large files are assembled after complete: wait for the document.
  const deadline = Date.now() + 30 * 60_000;
  for (let delay = 500; upload.status !== "completed"; delay = Math.min(5_000, delay * 1.5)) {
    if (upload.status === "failed" || upload.status === "cancelled" || upload.status === "expired") throw uploadFailure(upload);
    if (Date.now() > deadline) throw new WaitTimeoutError(uploadId, 1800);
    await sleep(delay, options.signal);
    upload = await json<Upload>("GET", `/uploads/${encodeURIComponent(uploadId)}`);
  }
  const fetched = await json<{ document: Document }>("GET", `/documents/${encodeURIComponent(String(upload.documentId))}`);
  return fetched.document;
}

/** Sends parts in ascending order, a few at a time, never more than PART_WINDOW ahead of the lowest unsent one. Each part retries on its own. */
async function sendParts(http: HttpClient, source: FileSource, upload: Upload, indexes: number[], options: RequestOptions, progress: (bytes: number) => void): Promise<void> {
  const order = [...new Set(indexes)].sort((a, b) => a - b);
  const done = new Set<number>();
  let next = 0;
  let failure: unknown;
  const worker = async () => {
    while (failure === undefined && next < order.length) {
      const lowest = order.find((index) => !done.has(index)) ?? Infinity;
      const index = order[next]!;
      if (index >= lowest + PART_WINDOW) {
        await sleep(20, options.signal);
        continue;
      }
      next++;
      const offset = index * upload.partSizeBytes;
      const length = Math.min(upload.partSizeBytes, source.size - offset);
      try {
        const bytes = await source.readRange(offset, length);
        await http.send({
          method: "PUT",
          path: `/uploads/${encodeURIComponent(upload.uploadId)}/parts/${index}`,
          body: bytes,
          headers: { "Content-Type": "application/octet-stream", "X-Part-SHA256": sha256(bytes) },
          retryable: true,
          options,
        }).then((response) => response.body?.cancel());
        done.add(index);
        progress(length);
      } catch (error) {
        failure ??= error;
      }
    }
  };
  await Promise.all(Array.from({ length: Math.min(PART_CONCURRENCY, order.length) }, worker));
  if (failure !== undefined) throw failure;
}

function uploadFailure(upload: Upload): OperationFailedError {
  return new OperationFailedError({ code: upload.error?.code ?? `UPLOAD_${String(upload.status).toUpperCase()}`, message: upload.error?.message ?? `The upload is ${upload.status}.` });
}
