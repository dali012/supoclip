/* eslint-disable @typescript-eslint/no-require-imports */
"use strict";

// Next writes NEXT_PUBLIC_APP_URL and NEXT_PUBLIC_API_URL into the files it
// builds. An image built by .github/workflows/images.yml is public, so it is
// built with made-up hosts, and this puts the real ones in when the container
// starts (`node --require`, see the Dockerfile). docs/prebuilt-images.md.
//
// A made-up host has the length of the real one: Next's prerendered data counts
// the characters of some of its strings.

const fs = require("node:fs");
const path = require("node:path");

const HOST = /(app|api)-host-x*\.invalid/g;
const TEXT = new Set([".js", ".cjs", ".mjs", ".json", ".html", ".rsc", ".body", ".meta", ".txt", ".xml", ".css", ".map"]);

function realHosts(env) {
  const hosts = {};
  for (const [kind, name] of [["app", "NEXT_PUBLIC_APP_URL"], ["api", "NEXT_PUBLIC_API_URL"]]) {
    const url = URL.parse(env[name] ?? "");
    if (url?.protocol !== "https:") throw new Error(`This image needs an https ${name}`);
    hosts[kind] = url.host;
  }
  return hosts;
}

function filesBelow(target) {
  if (!fs.statSync(target).isDirectory()) return [target];
  return fs.readdirSync(target, { recursive: true, withFileTypes: true })
    .filter((entry) => entry.isFile() && TEXT.has(path.extname(entry.name)))
    .map((entry) => path.join(entry.parentPath, entry.name));
}

function fillHosts(targets, env) {
  const hosts = realHosts(env);
  let changed = 0;
  for (const file of targets.flatMap(filesBelow)) {
    const before = fs.readFileSync(file, "utf8");
    const after = before.replace(HOST, (madeUp, kind) => {
      if (madeUp.length !== hosts[kind].length) {
        throw new Error(`This image was built for ${kind} hosts of ${madeUp.length} characters, not ${hosts[kind].length}`);
      }
      return hosts[kind];
    });
    if (after === before) continue;
    fs.writeFileSync(file, after);
    changed += 1;
  }
  return changed;
}

module.exports = { fillHosts };

if (process.env.PUBLIC_HOSTS_AT_START === "true" && !process.env.VITEST) {
  console.log(`Public hosts written to ${fillHosts([path.join(__dirname, ".next"), path.join(__dirname, "server.js")], process.env)} files`);
}
