// Builds dist/esm (ES modules + .d.ts, and the CLI) and dist/cjs (CommonJS + .d.ts) with tsc.
import { execFileSync } from "node:child_process";
import { chmodSync, mkdirSync, rmSync, writeFileSync } from "node:fs";
import { createRequire } from "node:module";
import path from "node:path";
import { fileURLToPath } from "node:url";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const tsc = createRequire(import.meta.url).resolve("typescript/bin/tsc");
rmSync(path.join(root, "dist"), { recursive: true, force: true });
for (const project of ["tsconfig.json", "tsconfig.cjs.json"]) execFileSync(process.execPath, [tsc, "-p", path.join(root, project)], { stdio: "inherit", cwd: root });
mkdirSync(path.join(root, "dist/cjs"), { recursive: true });
writeFileSync(path.join(root, "dist/cjs/package.json"), JSON.stringify({ type: "commonjs" }) + "\n");
chmodSync(path.join(root, "dist/esm/cli/main.js"), 0o755);
console.log("Built dist/esm and dist/cjs.");
