import type { FileInput, RequestOptions } from "./core/types.js";
import type { ProgressEvent } from "./core/uploads.js";
import type { ToolAssets, ToolId } from "./generated/tools.js";

/** Inline asset content (the signing certificate): sent in the request, never stored as a document. */
export interface InlineAsset {
  content: Uint8Array | string;
  fileName: string;
}

/** Options of a tool call: the request options plus waiting, assets and progress. */
export interface ToolCallOptions<T extends ToolId = ToolId> extends RequestOptions {
  /** Wait for the result (default). `false` returns the started `Operation`; call `operation.wait()` later. */
  wait?: boolean;
  /** How long to wait, in milliseconds. Default: the client's `waitTimeout` (15 minutes). */
  waitTimeout?: number;
  /** The tool's named asset files, for example `{ watermarkImage: "logo.png" }`. */
  assets?: Partial<Record<ToolAssets[T] & string, FileInput | InlineAsset>>;
  /** The filename of bytes or a stream given as input (the content type is detected from it). */
  filename?: string;
  /** Upload, processing and download progress. */
  onProgress?: (event: ProgressEvent) => void;
}

export interface ToolOptionSpec {
  name: string;
  type: "enum" | "number" | "boolean" | "string" | "array";
  required: boolean;
  description?: string;
  choices?: Array<string | boolean>;
  min?: number;
  max?: number;
  default?: string | number | boolean;
  when?: { field: string; values: Array<string | boolean | number> };
  format?: string;
}

export interface ToolAssetSpec {
  name: string;
  source: "document" | "inline";
  required: boolean;
  accepts: string[];
  when?: { field: string; values: Array<string | boolean | number> };
}

/** One tool of the catalog. */
export interface ToolSpec {
  name: string;
  description: string;
  group: string;
  minInputs: number;
  maxInputs: number;
  accepts: string[];
  extensions: string[];
  output: string | null;
  options: ToolOptionSpec[];
  assets: ToolAssetSpec[];
}
