import { defineConfig } from "vitest/config";
import tailwind from "@tailwindcss/vite";
export default defineConfig({
  plugins: [tailwind()],
  test: { include: ["src/**/*.test.ts"] },
  server: {
    port: 5173,
    strictPort: true,
    proxy: {
      "/api": {
        target: process.env.DUNGEONBOT_API_URL || "http://127.0.0.1:8090",
      },
      "/ws": {
        target: process.env.DUNGEONBOT_API_URL || "http://127.0.0.1:8090",
        ws: true,
      },
    },
  },
});
