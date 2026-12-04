import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

// In Docker Compose the API is reachable as http://backend-api:8000 (VITE_API_PROXY_TARGET).
const apiTarget = process.env.VITE_API_PROXY_TARGET ?? "http://localhost:8000";

export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    proxy: {
      "/api": { target: apiTarget, changeOrigin: true },
    },
  },
});
