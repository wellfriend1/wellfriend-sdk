import { createReadStream, createWriteStream, existsSync } from "node:fs";
import { open, stat, mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { basename, extname, join } from "node:path";
import { Readable } from "node:stream";
import { pipeline } from "node:stream/promises";
import { fileURLToPath } from "node:url";
import type { FileInput } from "./types.js";

/** A stored document a tool reads directly (nothing is uploaded). */
export interface DocumentSource {
  kind: "document";
  documentId: string;
  versionId?: string | undefined;
}

/** Content to upload: re-readable from the start (for retries) and by range (for resumable parts). */
export interface FileSource {
  kind: "file";
  filename: string;
  contentType: string;
  size: number;
  /** Opens a fresh stream of the bytes [start, end) . */
  open(start?: number, end?: number): Readable;
  /** Reads `length` bytes at `offset`. */
  readRange(offset: number, length: number): Promise<Uint8Array>;
  /** Removes a temporary copy, when one was made. */
  cleanup(): Promise<void>;
}

export type Source = DocumentSource | FileSource;

const TYPES: Record<string, string> = {
  ".pdf": "application/pdf",
  ".png": "image/png",
  ".jpg": "image/jpeg",
  ".jpeg": "image/jpeg",
  ".gif": "image/gif",
  ".webp": "image/webp",
  ".tif": "image/tiff",
  ".tiff": "image/tiff",
  ".bmp": "image/bmp",
  ".svg": "image/svg+xml",
  ".heic": "image/heic",
  ".heif": "image/heif",
  ".avif": "image/avif",
  ".doc": "application/msword",
  ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
  ".xls": "application/vnd.ms-excel",
  ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
  ".ppt": "application/vnd.ms-powerpoint",
  ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
  ".odt": "application/vnd.oasis.opendocument.text",
  ".ods": "application/vnd.oasis.opendocument.spreadsheet",
  ".odp": "application/vnd.oasis.opendocument.presentation",
  ".rtf": "application/rtf",
  ".csv": "text/csv",
  ".txt": "text/plain",
  ".md": "text/markdown",
  ".markdown": "text/markdown",
  ".html": "text/html",
  ".htm": "text/html",
  ".json": "application/json",
  ".xml": "application/xml",
  ".epub": "application/epub+zip",
  ".zip": "application/zip",
};

const EXTENSIONS: Record<string, string> = Object.fromEntries(
  Object.entries(TYPES).reverse().map(([extension, type]) => [type, extension]),
);
EXTENSIONS["image/jpeg"] = ".jpg";
EXTENSIONS["text/plain"] = ".txt";
EXTENSIONS["text/html"] = ".html";

/** The content type of a filename, from its extension. */
export function contentTypeOf(filename: string): string | undefined {
  return TYPES[extname(filename).toLowerCase()];
}

/** The usual extension of a content type (with the dot), or "". */
export function extensionOf(contentType: string): string {
  return EXTENSIONS[contentType.split(";")[0]!.trim().toLowerCase()] ?? "";
}

/** The content type of bytes, from their first bytes, when the name says nothing. */
export function sniff(bytes: Uint8Array): string | undefined {
  const starts = (...signature: number[]) => signature.every((byte, index) => bytes[index] === byte);
  if (starts(0x25, 0x50, 0x44, 0x46)) return "application/pdf";
  if (starts(0x89, 0x50, 0x4e, 0x47)) return "image/png";
  if (starts(0xff, 0xd8, 0xff)) return "image/jpeg";
  if (starts(0x47, 0x49, 0x46, 0x38)) return "image/gif";
  if (starts(0x52, 0x49, 0x46, 0x46) && bytes[8] === 0x57 && bytes[9] === 0x45) return "image/webp";
  if (starts(0x49, 0x49, 0x2a, 0x00) || starts(0x4d, 0x4d, 0x00, 0x2a)) return "image/tiff";
  return undefined;
}

const EXTENSION_FOR_SNIFF: Record<string, string> = { "application/pdf": ".pdf", "image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif", "image/webp": ".webp", "image/tiff": ".tif" };

const DOCUMENT_ID = /^doc_[A-Za-z0-9_-]{6,}$/;

function isReadable(value: unknown): value is Readable {
  return value instanceof Readable || (typeof value === "object" && value !== null && typeof (value as Readable).pipe === "function" && typeof (value as Readable).on === "function");
}

function isWebStream(value: unknown): value is ReadableStream<Uint8Array> {
  return typeof ReadableStream !== "undefined" && value instanceof ReadableStream;
}

function bytesSource(bytes: Uint8Array, filename: string, contentType: string | undefined): FileSource {
  const detected = contentType ?? contentTypeOf(filename) ?? sniff(bytes) ?? "application/octet-stream";
  const name = extname(filename) ? filename : `${filename}${EXTENSION_FOR_SNIFF[detected] ?? ""}`;
  return {
    kind: "file",
    filename: name,
    contentType: detected,
    size: bytes.byteLength,
    open: (start = 0, end = bytes.byteLength) => Readable.from([Buffer.from(bytes.buffer, bytes.byteOffset + start, Math.max(0, end - start))]),
    readRange: async (offset, length) => bytes.subarray(offset, offset + length),
    cleanup: async () => {},
  };
}

async function pathSource(path: string, filename: string | undefined, contentType: string | undefined, cleanup?: () => Promise<void>): Promise<FileSource> {
  const info = await stat(path);
  if (!info.isFile()) throw new TypeError(`${path} is not a file.`);
  const name = filename ?? basename(path);
  let type = contentType ?? contentTypeOf(name);
  if (!type) {
    const handle = await open(path, "r");
    try {
      const head = new Uint8Array(16);
      await handle.read(head, 0, 16, 0);
      type = sniff(head) ?? "application/octet-stream";
    } finally {
      await handle.close();
    }
  }
  return {
    kind: "file",
    filename: name,
    contentType: type,
    size: info.size,
    open: (start = 0, end = info.size) => (end <= start ? Readable.from([]) : createReadStream(path, { start, end: end - 1 })),
    readRange: async (offset, length) => {
      const handle = await open(path, "r");
      try {
        const buffer = new Uint8Array(length);
        let read = 0;
        while (read < length) {
          const { bytesRead } = await handle.read(buffer, read, length - read, offset + read);
          if (bytesRead === 0) throw new Error(`${path} changed while it was being uploaded.`);
          read += bytesRead;
        }
        return buffer;
      } finally {
        await handle.close();
      }
    },
    cleanup: cleanup ?? (async () => {}),
  };
}

/** A stream can be read once, so it is copied to a temporary file that retries and parts can re-read. */
async function spool(stream: Readable, filename: string, contentType: string | undefined): Promise<FileSource> {
  const dir = await mkdtemp(join(tmpdir(), "wellfriend-"));
  const path = join(dir, basename(filename) || "upload");
  await pipeline(stream, createWriteStream(path, { mode: 0o600 }));
  return pathSource(path, filename, contentType, () => rm(dir, { recursive: true, force: true }));
}

/** Turns any FileInput into something to upload or a stored document. */
export async function resolveInput(input: FileInput, hints: { filename?: string | undefined; contentType?: string | undefined } = {}): Promise<Source> {
  if (typeof input === "string") {
    if (DOCUMENT_ID.test(input) && !existsSync(input)) return { kind: "document", documentId: input };
    return pathSource(input, hints.filename, hints.contentType);
  }
  if (input instanceof URL) {
    if (input.protocol !== "file:") throw new TypeError("Only file: URLs can be uploaded; download remote files first.");
    return pathSource(fileURLToPath(input), hints.filename, hints.contentType);
  }
  if (input instanceof Uint8Array) return bytesSource(input, hints.filename ?? "file", hints.contentType);
  if (input instanceof ArrayBuffer) return bytesSource(new Uint8Array(input), hints.filename ?? "file", hints.contentType);
  if (typeof Blob !== "undefined" && input instanceof Blob) {
    const name = hints.filename ?? (input as File).name ?? "file";
    return bytesSource(new Uint8Array(await input.arrayBuffer()), name, hints.contentType ?? (input.type || undefined));
  }
  if (isReadable(input)) {
    const path = (input as Readable & { path?: string | Buffer }).path;
    if (typeof path === "string" && existsSync(path)) {
      input.destroy();
      return pathSource(path, hints.filename, hints.contentType);
    }
    if (!hints.filename) throw new TypeError("A stream needs a filename: pass { data: stream, filename }.");
    return spool(input, hints.filename, hints.contentType);
  }
  if (isWebStream(input)) {
    if (!hints.filename) throw new TypeError("A stream needs a filename: pass { data: stream, filename }.");
    return spool(Readable.fromWeb(input as never), hints.filename, hints.contentType);
  }
  if (input && typeof input === "object") {
    if ("documentId" in input && typeof input.documentId === "string") return { kind: "document", documentId: input.documentId, versionId: input.versionId ?? undefined };
    // A ToolResult (or anything with an `output`): the next step reads its output where it is stored.
    if ("output" in input && input.output && typeof input.output === "object") {
      const output = input.output as { documentId: string | null; versionId: string | null };
      if (!output.documentId) throw new TypeError("This output is inside an archive; save it, or pass the archive.");
      return { kind: "document", documentId: output.documentId, versionId: output.versionId ?? undefined };
    }
    if ("data" in input && "filename" in input) {
      const { data, filename, contentType } = input;
      return resolveInput(data as FileInput, { filename, contentType: contentType ?? hints.contentType });
    }
    if ("path" in input && typeof input.path === "string") return pathSource(input.path, input.filename ?? hints.filename, input.contentType ?? hints.contentType);
    if ("id" in input && typeof input.id === "string" && input.id.startsWith("doc_")) {
      return { kind: "document", documentId: input.id, versionId: input.currentVersion?.id };
    }
  }
  throw new TypeError("Unsupported input: pass a path, bytes, a Blob, a stream with a filename, or a stored document.");
}

/** The stem of an input's name, for default output names. */
export function inputStem(input: FileInput): string {
  if (typeof input === "string") return basename(input, extname(input));
  if (input && typeof input === "object" && "path" in input && typeof input.path === "string") return basename(input.path, extname(input.path));
  if (input && typeof input === "object" && "filename" in input && typeof input.filename === "string") return basename(input.filename, extname(input.filename));
  return "output";
}
