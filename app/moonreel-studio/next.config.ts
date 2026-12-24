import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  // Character reference uploads go through a server action.
  experimental: {
    serverActions: { bodySizeLimit: "10mb" },
    // Reference videos pass through src/proxy.ts, which otherwise cuts bodies at 10 MB.
    proxyClientMaxBodySize: "512mb",
  },
  // pg-boss and pg are server-only Node packages.
  serverExternalPackages: ["pg-boss", "pg"],
  cacheComponents: true,
  partialPrefetching: true,
  turbopack: {
    rules: {
      "*.css": {
        loaders: ["@tailwindcss/turbopack"],
        as: "*.css",
      },
    },
  },
};

export default nextConfig;
