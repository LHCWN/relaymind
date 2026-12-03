import { defineConfig } from "vitest/config";

export default defineConfig({
  test: {
    include: ["test/**/*.test.ts"],
    // The lock/ledger tests drive real file-system interleavings; a busy
    // Windows runner can exceed Vitest's 5 s default without a test bug.
    testTimeout: 30_000,
    hookTimeout: 30_000,
  },
});
