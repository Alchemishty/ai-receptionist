import type { Metadata } from "next";
import { Atkinson_Hyperlegible_Mono, Atkinson_Hyperlegible_Next } from "next/font/google";
import type { ReactNode } from "react";

import { LiveChangesProvider } from "@/live/LiveChangesProvider";

import { BehindScenesProvider } from "./BehindScenes";
import { DemoBanner } from "./DemoBanner";
import "./globals.css";
import { TopBar } from "./TopBar";

const atkinsonNext = Atkinson_Hyperlegible_Next({ subsets: ["latin"], variable: "--font-atkinson", display: "swap" });
const atkinsonMono = Atkinson_Hyperlegible_Mono({ subsets: ["latin"], variable: "--font-atkinson-mono", display: "swap" });

export const metadata: Metadata = {
  title: "Receptionist",
  description: "Try an AI receptionist that answers calls on your own number",
};

export default function RootLayout({ children }: { children: ReactNode }) {
  return (
    <html lang="en" className={`${atkinsonNext.variable} ${atkinsonMono.variable}`}>
      <body>
        <LiveChangesProvider>
          <BehindScenesProvider>
            <TopBar />
            <DemoBanner />
            <main className="page">{children}</main>
          </BehindScenesProvider>
        </LiveChangesProvider>
      </body>
    </html>
  );
}
