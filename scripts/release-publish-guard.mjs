#!/usr/bin/env node
// prepublishOnly guard for the public SDK/CLI packages. Publishing is only
// allowed from the release workflows, which set WELLFRIEND_RELEASE_PUBLISH=1
// after building, testing and checking the release tag against the version.
import { readFileSync } from "node:fs";
import { join, resolve } from "node:path";
import process from "node:process";
import { pathToFileURL } from "node:url";

export function checkReleasePublish(env = process.env, packageDirectory = process.cwd()) {
  const manifest = JSON.parse(readFileSync(join(packageDirectory, "package.json"), "utf8"));
  if (env.WELLFRIEND_RELEASE_PUBLISH !== "1") {
    return { ok: false, message: `Refusing to publish ${manifest.name}@${manifest.version}: publishing is only allowed from the release workflow (WELLFRIEND_RELEASE_PUBLISH=1).` };
  }
  if (env.WELLFRIEND_RELEASE_VERSION && env.WELLFRIEND_RELEASE_VERSION !== manifest.version) {
    return { ok: false, message: `Refusing to publish ${manifest.name}@${manifest.version}: release tag version ${env.WELLFRIEND_RELEASE_VERSION} does not match package.json.` };
  }
  return { ok: true, message: `Release publish of ${manifest.name}@${manifest.version} allowed.` };
}

if (process.argv[1] && import.meta.url === pathToFileURL(resolve(process.argv[1])).href) {
  const result = checkReleasePublish();
  (result.ok ? console.log : console.error)(result.message);
  process.exit(result.ok ? 0 : 1);
}
