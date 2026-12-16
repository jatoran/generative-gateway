import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  reactCompiler: true,
  async rewrites() {
    return [
      {
        source: "/gw/:path*",
        destination: process.env.NEXT_PUBLIC_GATEWAY_ORIGIN || "http://localhost:8190/:path*",
      },
    ];
  },
};

export default nextConfig;
