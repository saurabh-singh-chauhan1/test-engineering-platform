import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

// In development the API runs on :8000 (`testeng api`); in production the API serves this build itself.
const api = "http://localhost:8000";
const paths = ["/repos", "/runs", "/auth", "/me", "/health"];

export default defineConfig({
  // The static demo is served from any folder (a Hugging Face static Space), so its asset links are relative.
  base: process.env.VITE_STATIC === "1" ? "./" : "/",
  plugins: [react()],
  server: { proxy: Object.fromEntries(paths.map((p) => [p, api])) },
  build: {
    rollupOptions: {
      output: { manualChunks: { charts: ["recharts"] } },
    },
  },
});
