import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// При разработке API берётся у запущенного `monitor web`
export default defineConfig({
  plugins: [react()],
  server: { proxy: { "/api": "http://127.0.0.1:8000" } },
});
