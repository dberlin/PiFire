import { mkdirSync, mkdtempSync, readdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { extname, join, relative, resolve } from "node:path";
import { fileURLToPath } from "node:url";

import { describe, expect, it } from "@rstest/core";
import * as ts from "typescript/ast";
import { API, ModuleKind, ModuleResolutionKind } from "typescript/async";

import { extractFrontendWebTransports } from "../../../scripts/extractWebTransports";

const WEB_ROOT = fileURLToPath(new URL("../../..", import.meta.url));
// The schemas stayed in web-react but the generated TypeScript did not, so
// this test needs a repository root beside WEB_ROOT to reach it.
const REPO_ROOT = join(WEB_ROOT, "..");
const HELPERS_ROOT = join(WEB_ROOT, "src/helpers");
const SCANNED_ROOTS = [HELPERS_ROOT, join(REPO_ROOT, "packages/pifire-core/src")];
const MANIFEST_PATH = join(WEB_ROOT, "schema/contracts/manifest.json");
const LEGACY_MIRROR_NAMES: Record<string, true> = {
  AdminEnvelope: true,
  LogsMetadataEnvelope: true,
  SystemCmd: true,
  TunerEnvelope: true,
  UpdateEnvelope: true,
};

function exportedDeclarationNames(sourceFile: ts.SourceFile): string[] {
  return sourceFile.statements.flatMap((statement) => {
    if (!ts.isInterfaceDeclaration(statement) && !ts.isTypeAliasDeclaration(statement)) return [];
    const exported = statement.modifiers?.some(
      (modifier) => modifier.kind === ts.SyntaxKind.ExportKeyword,
    );
    return exported ? [statement.name.text] : [];
  });
}

function filesBelow(root: string): string[] {
  const files: string[] = [];
  for (const entry of readdirSync(root, { withFileTypes: true })) {
    const path = join(root, entry.name);
    if (entry.isDirectory()) files.push(...filesBelow(path));
    else if ([".ts", ".tsx"].includes(extname(entry.name)) && !entry.name.endsWith(".gen.ts")) {
      files.push(path);
    }
  }
  return files;
}

function generatedArtifacts(): Array<{ schema: string; typescript: string }> {
  const manifest = JSON.parse(readFileSync(MANIFEST_PATH, "utf8")) as Record<string, string>;
  const schemaRoot = join(WEB_ROOT, "schema/contracts");
  const typescriptRoot = join(REPO_ROOT, "packages/pifire-core/src/contracts");
  return Object.entries(manifest).map(([schema, typescript]) => ({
    schema: resolve(schemaRoot, schema),
    typescript: resolve(typescriptRoot, typescript),
  }));
}

async function generatedContractExports(filename: string): Promise<Set<string>> {
  await using api = new API();
  await using program = await api.createProgram([filename], {
    module: ModuleKind.ESNext,
    moduleResolution: ModuleResolutionKind.Bundler,
    noEmit: true,
    skipLibCheck: true,
    target: ts.ScriptTarget.ESNext,
  });
  const source = await program.getSourceFile(filename);
  if (source === undefined) throw new Error(`Generated contract is absent: ${filename}`);
  const { checker } = program.getProject();
  const moduleSymbol = await checker.getSymbolAtLocation(source);
  if (moduleSymbol === undefined)
    throw new Error(`Generated contract is not a module: ${filename}`);
  return new Set((await checker.getExportsOfModule(moduleSymbol)).map(({ name }) => name));
}

function memberNames(members: ts.NodeArray<ts.TypeElement>): Set<string> {
  const names = new Set<string>();
  for (const member of members) {
    if (!ts.isPropertySignatureDeclaration(member)) continue;
    if (ts.isIdentifier(member.name) || ts.isStringLiteral(member.name))
      names.add(member.name.text);
  }
  return names;
}

function isEnvelopeMembers(members: ts.NodeArray<ts.TypeElement>): boolean {
  const names = memberNames(members);
  return names.has("result") && names.has("data");
}

function containsJsonCall(node: ts.Node): boolean {
  let found = false;
  const visit = (child: ts.Node) => {
    if (
      ts.isCallExpression(child) &&
      ts.isPropertyAccessExpression(child.expression) &&
      child.expression.name.text === "json"
    ) {
      found = true;
      return;
    }
    child.forEachChild(visit);
  };
  visit(node);
  return found;
}

function pythonOwnedNames(): Set<string> {
  const names = new Set<string>();
  for (const artifact of generatedArtifacts()) {
    const schema = JSON.parse(readFileSync(artifact.schema, "utf8")) as {
      $defs?: Record<string, unknown>;
      title?: string;
    };
    for (const name of Object.keys(schema.$defs ?? {})) names.add(name);
    if (schema.title && /^[A-Za-z_$][\w$]*$/.test(schema.title)) names.add(schema.title);
  }
  return names;
}

async function residualMirrors(
  roots: readonly string[],
  ownedNames: ReadonlySet<string>,
): Promise<string[]> {
  await using api = new API();
  const residuals = new Set<string>();
  const filesByRoot = roots.flatMap((root) =>
    filesBelow(root).map((filename) => ({ root, filename })),
  );
  for (const { root, filename } of filesByRoot) {
    await using file = await api.createSourceFileFromFile(filename);
    const { sourceFile } = file;
    const localDeclarations = new Set<string>();
    for (const statement of sourceFile.statements) {
      if (ts.isInterfaceDeclaration(statement) || ts.isTypeAliasDeclaration(statement)) {
        const name = statement.name.text;
        localDeclarations.add(name);
      }
    }

    const addNamed = (name: string) => residuals.add(`${relative(root, filename)}:${name}`);
    const inspectWireType = (type: ts.TypeNode, expression: ts.Expression) => {
      if (!containsJsonCall(expression)) return;
      if (ts.isTypeLiteralNode(type) && isEnvelopeMembers(type.members)) {
        residuals.add(`${relative(root, filename)}:<inline-envelope>`);
      } else if (
        ts.isTypeReferenceNode(type) &&
        ts.isIdentifier(type.typeName) &&
        localDeclarations.has(type.typeName.text) &&
        (ownedNames.has(type.typeName.text) || LEGACY_MIRROR_NAMES[type.typeName.text])
      ) {
        addNamed(type.typeName.text);
      }
    };

    const visit = (node: ts.Node) => {
      if (ts.isInterfaceDeclaration(node)) {
        if (LEGACY_MIRROR_NAMES[node.name.text] || isEnvelopeMembers(node.members)) {
          addNamed(node.name.text);
        }
      } else if (ts.isTypeAliasDeclaration(node)) {
        if (
          LEGACY_MIRROR_NAMES[node.name.text] ||
          (ts.isTypeLiteralNode(node.type) && isEnvelopeMembers(node.type.members))
        ) {
          addNamed(node.name.text);
        }
      } else if (ts.isAsExpression(node)) {
        inspectWireType(node.type, node.expression);
      } else if (ts.isVariableDeclaration(node) && node.type && node.initializer) {
        inspectWireType(node.type, node.initializer);
      }
      node.forEachChild(visit);
    };
    visit(sourceFile);
  }
  return [...residuals].sort();
}
describe("generated web contract ownership", () => {
  it("reports a renamed envelope mirror", async () => {
    const root = mkdtempSync(join(tmpdir(), "pifire-contract-inventory-"));
    try {
      writeFileSync(
        join(root, "renamed.ts"),
        "interface TransportBody { result?: string; message?: string; data?: unknown }",
      );
      expect(await residualMirrors([root], pythonOwnedNames())).toEqual([
        "renamed.ts:TransportBody",
      ]);
    } finally {
      rmSync(root, { recursive: true, force: true });
    }
  });

  it("reports an inline envelope mirror at JSON consumption", async () => {
    const root = mkdtempSync(join(tmpdir(), "pifire-contract-inventory-"));
    try {
      writeFileSync(
        join(root, "inline.ts"),
        "async function read(response: Response) { return (await response.json()) as { result?: string; message?: string; data?: unknown }; }",
      );
      expect(await residualMirrors([root], pythonOwnedNames())).toEqual([
        "inline.ts:<inline-envelope>",
      ]);
    } finally {
      rmSync(root, { recursive: true, force: true });
    }
  });

  it("reports a generated-name declaration when it is used as a JSON wire body", async () => {
    const root = mkdtempSync(join(tmpdir(), "pifire-contract-inventory-"));
    try {
      writeFileSync(
        join(root, "wire.ts"),
        "interface AdminState { selected: boolean } async function read(response: Response) { return (await response.json()) as AdminState; }",
      );
      expect(await residualMirrors([root], pythonOwnedNames())).toEqual(["wire.ts:AdminState"]);
    } finally {
      rmSync(root, { recursive: true, force: true });
    }
  });

  it("allows a same-name frontend-local view type outside wire use", async () => {
    const root = mkdtempSync(join(tmpdir(), "pifire-contract-inventory-"));
    try {
      writeFileSync(join(root, "local.ts"), "interface AdminState { selected: boolean }");
      expect(await residualMirrors([root], pythonOwnedNames())).toEqual([]);
    } finally {
      rmSync(root, { recursive: true, force: true });
    }
  });

  it("derives finite file-listing endpoints from the URL template and FileKind domain", async () => {
    const root = mkdtempSync(join(tmpdir(), "pifire-transport-source-"));
    const files = join(root, "files");
    mkdirSync(files);
    const fileTypes = join(files, "fileTypes.ts");
    const filesApi = join(files, "filesApi.ts");
    try {
      writeFileSync(fileTypes, 'export type FileKind = "cookfiles" | "recipes";');
      writeFileSync(
        filesApi,
        'import type { FileKind } from "./fileTypes"; async function fetchFileListing(kind: FileKind, baseUrl: string) { return fetch(`\u0024{baseUrl}/api/files/\u0024{kind}`); }',
      );
      const listingNames = async () =>
        (await extractFrontendWebTransports(root)).json.map((entry) => entry.name).sort();
      expect(await listingNames()).toEqual(["GET /api/files/cookfiles", "GET /api/files/recipes"]);

      writeFileSync(fileTypes, 'export type FileKind = "cookfiles" | "recipes" | "snapshots";');
      expect(await listingNames()).toEqual([
        "GET /api/files/cookfiles",
        "GET /api/files/recipes",
        "GET /api/files/snapshots",
      ]);

      writeFileSync(
        filesApi,
        'import type { FileKind } from "./fileTypes"; async function fetchFileListing(kind: FileKind, baseUrl: string) { return fetch(`\u0024{baseUrl}/api/archive/\u0024{kind}`); }',
      );
      expect(await listingNames()).toEqual([
        "GET /api/archive/cookfiles",
        "GET /api/archive/recipes",
        "GET /api/archive/snapshots",
      ]);
    } finally {
      rmSync(root, { recursive: true, force: true });
    }
  });

  it("discovers mutation endpoints with encoded resource IDs", async () => {
    const root = mkdtempSync(join(tmpdir(), "pifire-transport-resource-"));
    try {
      writeFileSync(
        join(root, "resource.ts"),
        [
          'function update(baseUrl: string, id: string) { return fetch(`${baseUrl}/api/resources/${encodeURIComponent(id)}`, { method: "PUT" }); }',
          'function remove(baseUrl: string, id: string) { return fetch(`${baseUrl}/api/resources/${encodeURIComponent(id)}?confirm=true`, { method: "DELETE" }); }',
        ].join("\n"),
      );
      const { json } = await extractFrontendWebTransports(root);
      expect(json.map((entry) => entry.name).sort()).toEqual([
        "DELETE /api/resources/<>",
        "PUT /api/resources/<>",
      ]);
    } finally {
      rmSync(root, { recursive: true, force: true });
    }
  });

  it("exports each generated contract declaration from exactly one manifest artifact", async () => {
    await using api = new API();
    const owners = new Map<string, string[]>();
    for (const artifact of generatedArtifacts()) {
      await using file = await api.createSourceFileFromFile(artifact.typescript);
      const names = exportedDeclarationNames(file.sourceFile);
      for (const name of names) {
        const paths = owners.get(name) ?? [];
        paths.push(relative(WEB_ROOT, artifact.typescript));
        owners.set(name, paths);
      }
    }
    const duplicates = [...owners]
      .filter(([, paths]) => paths.length > 1)
      .map(([name, paths]) => `${name}: ${paths.join(", ")}`)
      .sort();
    expect(duplicates).toEqual([]);
  });

  it("does not export the retired manual MPC activation wire contracts", async () => {
    const learning = generatedArtifacts().find(({ schema }) =>
      schema.endsWith("learning.schema.json"),
    );
    if (learning === undefined) throw new Error("Learning contract is absent from the manifest");

    const exports = await generatedContractExports(learning.typescript);
    expect(exports.has("ModelActivationRequest")).toBe(false);
    expect(exports.has("ModelActivationAccepted")).toBe(false);
    expect(exports.has("ModelActivationAcknowledgement")).toBe(false);
  });

  it("publishes the complete PID-SP schema-2 learning contract and nullable unavailable basin", () => {
    const schema = JSON.parse(
      readFileSync(join(WEB_ROOT, "schema/contracts/learning.schema.json"), "utf8"),
    ) as {
      $defs: Record<
        string,
        {
          required?: string[];
          properties?: Record<string, unknown>;
          anyOf?: Array<{ $ref?: string }>;
        }
      >;
    };
    const report = schema.$defs.PidSpLearningReport;
    expect([...(report?.required ?? [])].sort()).toEqual(
      [
        "schema_version",
        "controller",
        "status",
        "live",
        "revision",
        "gates",
        "confirmation",
        "identifier",
        "predictor",
        "checkpoint",
        "comparison",
        "active_model",
        "delay_evidence",
        "failure",
      ].sort(),
    );
    expect(schema.$defs.PidSpCheckpointModel?.required).toEqual([
      "schema_version",
      "revision",
      "provenance",
      "selected",
    ]);
    expect(schema.$defs.PidSpCheckpointParameters?.anyOf?.map((item) => item.$ref)).toEqual([
      "#/$defs/IpdtPidSpParameters",
      "#/$defs/FopdtPidSpParameters",
      "#/$defs/SopdtPidSpParameters",
    ]);
    expect(schema.$defs.SopdtPidSpParameters?.required).toEqual(["K", "tau_1", "tau_2", "theta"]);
    expect(
      JSON.stringify(schema.$defs.PidSpFormComparisonReport?.properties?.basin_lower_s),
    ).toContain('"null"');
  });

  it("keeps migrated helpers free of Python-owned interface and type declarations", async () => {
    const residuals = await residualMirrors(SCANNED_ROOTS, pythonOwnedNames());
    expect(residuals).toEqual([]);
  });
});
