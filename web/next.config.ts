import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  reactStrictMode: true,
  devIndicators: false, // the dev badge sat over the page corner
  // Links from before the redesign (spec §5) keep working.
  async redirects() {
    return [
      { source: "/traces", destination: "/developer", permanent: false },
      { source: "/traces/:callId", destination: "/developer/traces/:callId", permanent: false },
      { source: "/calls", destination: "/dashboard", permanent: false },
      { source: "/calls/:callId", destination: "/dashboard?call=:callId", permanent: false },
      { source: "/memory", destination: "/dashboard/memory", permanent: false },
      { source: "/simulator", destination: "/", permanent: false },
      { source: "/owner", destination: "/", permanent: false },
      { source: "/onboarding", destination: "/dashboard/setup", permanent: false },
    ];
  },
};

export default nextConfig;
