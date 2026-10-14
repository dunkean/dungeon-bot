import { defineConfig } from "@playwright/test";
import path from "node:path";
export default defineConfig({
  testDir: "./e2e",
  workers: 1,
  timeout: 60000,
  use: {
    baseURL: process.env.DUNGEONBOT_TEST_URL || "http://localhost:5173",
    headless: true,
    permissions: ["microphone"],
    launchOptions: {
      args: [
        "--use-fake-ui-for-media-stream",
        "--use-fake-device-for-media-stream",
        `--use-file-for-fake-audio-capture=${path.resolve(process.env.DUNGEONBOT_TEST_WAV || "../../fixtures/demo-microphone.wav")}`,
      ],
    },
  },
  reporter: "list",
});
