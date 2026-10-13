import { defineConfig } from "vitest/config";
import tailwind from "@tailwindcss/vite";
export default defineConfig({
  plugins: [tailwind()],
  test: { include: ["src/**/*.test.ts"] },
  server: {
    port: 5173,
    strictPort: true,
    proxy: {
      "/api": { target: "http://127.0.0.1:8090" },
      "/ws": { target: "ws://127.0.0.1:8090", ws: true },
    },
  },
});
