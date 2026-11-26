import { createWriteStream } from "node:fs";
import { mkdir, rename, rm, stat } from "node:fs/promises";
import { dirname, join } from "node:path";
import { Readable } from "node:stream";
import { pipeline } from "node:stream/promises";

/** Whether `target` names a directory: it exists as one, or ends with a path separator. */
export async function isDirectoryTarget(target: string): Promise<boolean> {
  if (/[\\/]$/.test(target)) return true;
  try {
    return (await stat(target)).isDirectory();
  } catch {
    return false;
  }
}

/** Streams `body` to `path` through a temporary file, so a failed download never leaves a partial file. */
export async function writeStream(body: ReadableStream<Uint8Array>, path: string): Promise<void> {
  await mkdir(dirname(path), { recursive: true });
  const partial = `${path}.${process.pid}.part`;
  try {
    await pipeline(Readable.fromWeb(body as never), createWriteStream(partial));
    await rename(partial, path);
  } catch (error) {
    await rm(partial, { force: true });
    throw error;
  }
}

function filenameOf(disposition: string | null): string | undefined {
  if (!disposition) return undefined;
  const extended = /filename\*=(?:UTF-8'')?([^;]+)/i.exec(disposition);
  if (extended?.[1]) {
    try {
      return decodeURIComponent(extended[1].trim().replace(/^"|"$/g, ""));
    } catch {}
  }
  const plain = /filename="?([^";]+)"?/i.exec(disposition);
  return plain?.[1]?.trim();
}

/** A file the API sent. The body streams: read it once, with `save`, `bytes`, `text` or `stream`. */
export class BinaryResponse {
  readonly contentType: string;
  readonly filename: string | undefined;
  /** Size in bytes, when the API sent Content-Length. */
  readonly size: number | undefined;
  readonly headers: Headers;
  private readonly response: Response;
  private used = false;

  private constructor(response: Response) {
    this.response = response;
    this.headers = response.headers;
    this.contentType = response.headers.get("content-type")?.split(";")[0]?.trim() || "application/octet-stream";
    this.filename = filenameOf(response.headers.get("content-disposition"));
    const length = Number(response.headers.get("content-length"));
    this.size = Number.isFinite(length) && length >= 0 && response.headers.has("content-length") ? length : undefined;
  }

  /** @internal */
  static from(response: Response): BinaryResponse {
    return new BinaryResponse(response);
  }

  /** The body as a web stream. */
  stream(): ReadableStream<Uint8Array> {
    if (this.used) throw new Error("The body was already read.");
    this.used = true;
    return this.response.body ?? new ReadableStream({ start: (controller) => controller.close() });
  }

  async bytes(): Promise<Uint8Array> {
    const chunks: Uint8Array[] = [];
    let total = 0;
    const reader = this.stream().getReader();
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      chunks.push(value);
      total += value.byteLength;
    }
    const out = new Uint8Array(total);
    let offset = 0;
    for (const chunk of chunks) {
      out.set(chunk, offset);
      offset += chunk.byteLength;
    }
    return out;
  }

  async text(): Promise<string> {
    return new TextDecoder().decode(await this.bytes());
  }

  /** Streams the body to `path` (into it, under the sent filename, when `path` is a directory) and returns the path written. */
  async save(path: string, fallbackName = "download"): Promise<string> {
    const target = (await isDirectoryTarget(path)) ? join(path, this.filename ?? fallbackName) : path;
    await writeStream(this.stream(), target);
    return target;
  }

  /** Discards the body. */
  async cancel(): Promise<void> {
    if (!this.used) {
      this.used = true;
      await this.response.body?.cancel().catch(() => undefined);
    }
  }
}
