import { defineConfig } from "vitest/config";

export default defineConfig({
  base: "/app/",
  server: {
    proxy: {
      "/api": "http://127.0.0.1:8080",
      "/auth": "http://127.0.0.1:8080",
    },
  },
  test: { environment: "jsdom", setupFiles: ["./tests/setup.ts"] },
});
