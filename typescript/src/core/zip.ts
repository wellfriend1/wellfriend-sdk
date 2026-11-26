// Extracts a ZIP archive from disk entry by entry (stored or deflated), never holding it in memory.
import { createReadStream, createWriteStream } from "node:fs";
import { mkdir, open } from "node:fs/promises";
import { basename, join } from "node:path";
import { pipeline } from "node:stream/promises";
import { createInflateRaw } from "node:zlib";

interface Entry {
  name: string;
  method: number;
  compressedSize: number;
  localOffset: number;
}

async function readAt(handle: Awaited<ReturnType<typeof open>>, position: number, length: number): Promise<Buffer> {
  const buffer = Buffer.alloc(length);
  const { bytesRead } = await handle.read(buffer, 0, length, position);
  return buffer.subarray(0, bytesRead);
}

async function entries(path: string): Promise<{ list: Entry[]; dataOffset: (entry: Entry) => Promise<number>; close: () => Promise<void> }> {
  const handle = await open(path, "r");
  const { size } = await handle.stat();
  const tailLength = Math.min(size, 65_557);
  const tail = await readAt(handle, size - tailLength, tailLength);
  let end = -1;
  for (let index = tail.length - 22; index >= 0; index--) if (tail.readUInt32LE(index) === 0x06054b50) { end = index; break; }
  if (end < 0) { await handle.close(); throw new Error("The output is not a ZIP archive."); }
  const count = tail.readUInt16LE(end + 10);
  const directorySize = tail.readUInt32LE(end + 12);
  const directoryOffset = tail.readUInt32LE(end + 16);
  if (directoryOffset === 0xffffffff || count === 0xffff) { await handle.close(); throw new Error("ZIP64 archives are not supported; save the archive instead of a directory."); }
  const directory = await readAt(handle, directoryOffset, directorySize);
  const list: Entry[] = [];
  for (let offset = 0, index = 0; index < count && offset + 46 <= directory.length; index++) {
    if (directory.readUInt32LE(offset) !== 0x02014b50) break;
    const method = directory.readUInt16LE(offset + 10);
    const compressedSize = directory.readUInt32LE(offset + 20);
    const nameLength = directory.readUInt16LE(offset + 28);
    const extraLength = directory.readUInt16LE(offset + 30);
    const commentLength = directory.readUInt16LE(offset + 32);
    const localOffset = directory.readUInt32LE(offset + 42);
    const name = directory.subarray(offset + 46, offset + 46 + nameLength).toString("utf8");
    list.push({ name, method, compressedSize, localOffset });
    offset += 46 + nameLength + extraLength + commentLength;
  }
  const dataOffset = async (entry: Entry) => {
    const local = await readAt(handle, entry.localOffset, 30);
    return entry.localOffset + 30 + local.readUInt16LE(26) + local.readUInt16LE(28);
  };
  return { list, dataOffset, close: () => handle.close() };
}

/** Writes every file of the archive at `zipPath` into `directory` (flattened to base names) and returns the paths. */
export async function extractZip(zipPath: string, directory: string): Promise<string[]> {
  const archive = await entries(zipPath);
  const written: string[] = [];
  const used = new Set<string>();
  try {
    await mkdir(directory, { recursive: true });
    for (const entry of archive.list) {
      if (entry.name.endsWith("/")) continue;
      let name = basename(entry.name.replace(/\\/g, "/")) || "file";
      for (let n = 2; used.has(name); n++) name = name.replace(/(\.[^.]*)?$/, `-${n}$1`);
      used.add(name);
      const start = await archive.dataOffset(entry);
      const target = join(directory, name);
      const raw = entry.compressedSize ? createReadStream(zipPath, { start, end: start + entry.compressedSize - 1 }) : null;
      if (!raw) await pipeline(async function* () {}, createWriteStream(target));
      else if (entry.method === 0) await pipeline(raw, createWriteStream(target));
      else if (entry.method === 8) await pipeline(raw, createInflateRaw(), createWriteStream(target));
      else throw new Error(`Unsupported compression in ${entry.name}.`);
      written.push(target);
    }
  } finally {
    await archive.close();
  }
  return written;
}
