// Fails (exit 1) when src/api/schema.d.ts is not what openapi-typescript generates from
// openapi.json, so the TS types can't silently drift from the API contract. Fix: pnpm gen.
import { execFileSync } from "node:child_process";
import { existsSync, mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

const WEB_DIRECTORY = fileURLToPath(new URL("..", import.meta.url));
const CHECKED_IN_TYPES_PATH = join(WEB_DIRECTORY, "src", "api", "schema.d.ts");
const GENERATOR_PATH = join(WEB_DIRECTORY, "node_modules", ".bin", "openapi-typescript");

function generatedTypes() {
  const temporaryDirectory = mkdtempSync(join(tmpdir(), "receptionist-gen-check-"));
  try {
    const generatedTypesPath = join(temporaryDirectory, "schema.d.ts");
    execFileSync(GENERATOR_PATH, ["openapi.json", "-o", generatedTypesPath], {
      cwd: WEB_DIRECTORY,
      stdio: ["ignore", "ignore", "inherit"],
    });
    return readFileSync(generatedTypesPath, "utf8");
  } finally {
    rmSync(temporaryDirectory, { recursive: true, force: true });
  }
}

if (!existsSync(CHECKED_IN_TYPES_PATH)) {
  console.error("gen:check: src/api/schema.d.ts is missing; run pnpm gen");
  process.exit(1);
}
if (generatedTypes() !== readFileSync(CHECKED_IN_TYPES_PATH, "utf8")) {
  console.error("gen:check: src/api/schema.d.ts differs from what openapi.json generates; run pnpm gen");
  process.exit(1);
}
console.log("gen:check: src/api/schema.d.ts matches openapi.json");
