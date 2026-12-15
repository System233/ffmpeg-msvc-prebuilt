import { readFileSync, mkdtempSync, writeFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { resolve, join } from "node:path";
import { spawnSync } from "node:child_process";
import { describe, it, expect } from "vitest";
import Ajv2020 from "ajv/dist/2020.js";
import addFormats from "ajv-formats";

const workflow = readFileSync(".github/workflows/pages.yml", "utf8");

describe("Pages release catalog workflow", () => {
  it("deploys directly when the web branch changes", () => {
    expect(workflow).toContain("branches: [web]");
    expect(workflow).toContain("push:");
    expect(workflow).toContain("sparse-checkout: schema");
    expect(workflow).toContain("pnpm prepareData");
    expect(workflow).toContain("path: web/build/client");
    expect(workflow).toContain("actions/deploy-pages@");
    expect(workflow).not.toMatch(
      /repository_dispatch|workflow_call|\.github\/workflows\/.+@main/,
    );
  });
});

describe("Release catalog validation", () => {
  it.each([
    ["missing index", undefined],
    ["corrupt JSON", "not JSON"],
    ["unsupported schema", '{"schema":2,"releases":[],"master":[]}'],
    ["missing shard", '{"schema":1,"releases":["9.1"],"master":[]}'],
  ])("rejects %s before publication", (_name, index) => {
    const root = mkdtempSync(join(tmpdir(), "catalog-validation-"));
    try {
      if (index !== undefined) writeFileSync(join(root, "index.json"), index);
      const result = spawnSync(
        process.execPath,
        ["--import", "tsx", "scripts/prepare-data.ts"],
        {
          encoding: "utf8",
          env: {
            ...process.env,
            CATALOG_DIR: root,
            SCHEMA_DIR: resolve(process.env.SCHEMA_DIR ?? "schema"),
          },
        },
      );
      expect(result.status).not.toBe(0);
      // A child process that cannot start is not a successful rejection.
      expect(result.error).toBeUndefined();
      expect(result.stderr).toMatch(
        /index\.json|SyntaxError|Invalid catalog|releases[\\/]9\.1\.json/,
      );
    } finally {
      rmSync(root, { recursive: true, force: true });
    }
  });
});

it("accepts new notice identifiers without schema changes", () => {
  const schema = JSON.parse(
    readFileSync(
      resolve(process.env.SCHEMA_DIR ?? "schema", "shard.schema.json"),
      "utf8",
    ),
  );
  const ajv = new Ajv2020({ strict: false });
  addFormats(ajv);
  const validate = ajv.compile({
    $defs: schema.$defs,
    $ref: "#/$defs/variant",
  });
  const binary = {
    file: "test.zip",
    url: "https://example.com/test.zip",
    size: 1,
    sha256: "a".repeat(64),
  };
  expect(validate({ binary })).toBe(true);
  for (const note of [
    "legacy-lgpl-licensing",
    "ci-rebuild-20261128",
    "legacy-lgpl-licensing,ci-rebuild-20261128",
    "new-notice,another-notice",
  ]) {
    expect(validate({ binary, note })).toBe(true);
  }
  for (const note of [[], ["legacy-lgpl-licensing"], 1, null]) {
    expect(validate({ binary, note })).toBe(false);
  }
  expect(
    validate({
      binary,
      format: 1,
      abi: "b".repeat(64),
      note: "future-notice",
    }),
  ).toBe(true);
});
