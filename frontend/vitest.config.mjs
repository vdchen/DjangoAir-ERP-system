import { defineConfig } from "vitest/config";
import vue from "@vitejs/plugin-vue";

export default defineConfig({
  plugins: [vue()],
  define: {
    __ENABLE_DEMO_CREDS__: false,
  },
  test: {
    environment: "happy-dom",
  },
});
