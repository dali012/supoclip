import fs from "node:fs";
import os from "node:os";
import path from "node:path";

import { afterEach, beforeEach, describe, expect, it } from "vitest";

import { fillHosts } from "../../public-hosts.cjs";

const env = { NEXT_PUBLIC_APP_URL: "https://clips.example.com", NEXT_PUBLIC_API_URL: "https://clips-api.example.com" };
const app = "app-host-.invalid"; // 17 characters, like clips.example.com
const api = "api-host-xxxx.invalid"; // 21, like clips-api.example.com

describe("fillHosts", () => {
  let directory: string;
  beforeEach(() => {
    directory = fs.mkdtempSync(path.join(os.tmpdir(), "public-hosts-"));
    fs.mkdirSync(path.join(directory, "static"));
  });
  afterEach(() => fs.rmSync(directory, { recursive: true }));

  it("replaces both hosts everywhere, once", () => {
    const page = path.join(directory, "static", "page.js");
    fs.writeFileSync(page, `"https://${app}/x";"https://${api}";"${app}"`);
    fs.writeFileSync(path.join(directory, "other.json"), "{}");
    expect(fillHosts([directory], env)).toBe(1);
    expect(fs.readFileSync(page, "utf8")).toBe(
      '"https://clips.example.com/x";"https://clips-api.example.com";"clips.example.com"',
    );
    expect(fillHosts([directory], env)).toBe(0);
  });

  it("refuses a host of another length", () => {
    fs.writeFileSync(path.join(directory, "page.js"), app);
    expect(() => fillHosts([directory], { ...env, NEXT_PUBLIC_APP_URL: "https://www.example.org.uk" })).toThrow(/17 characters/);
  });

  it("refuses to start without the real addresses", () => {
    expect(() => fillHosts([directory], { ...env, NEXT_PUBLIC_API_URL: "http://localhost:8000" })).toThrow(/NEXT_PUBLIC_API_URL/);
  });
});
