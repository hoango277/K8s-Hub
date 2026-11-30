import type { NextConfig } from "next";

// No `rewrites` to forward to the backend: a rewrite buffers the whole response
// before returning it, which breaks the chat's SSE stream. Forwarding is done by
// src/app/api/backend/[...path]/route.ts instead.
const nextConfig: NextConfig = {
  reactStrictMode: true,
  // The container image (frontend/Dockerfile) runs `node server.js` from
  // .next/standalone: only the traced server files, not all of node_modules.
  // `next dev` and `next start` are unaffected.
  output: "standalone",
};

export default nextConfig;
