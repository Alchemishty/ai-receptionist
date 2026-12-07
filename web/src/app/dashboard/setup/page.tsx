"use client";
// Your setup (redesign spec §8.3): the onboarding answers, editable in place, and Reset to demo.
// Each section is a settings row: what it is on the left, its controls on the right.
import { useRouter } from "next/navigation";
import type { ReactNode } from "react";

import { ProfileForm } from "@/app/onboarding/ProfileForm";
import { ResetDemo } from "@/app/onboarding/ResetDemo";
import { Vips } from "@/app/onboarding/steps/Vips";

import { SetupModes } from "./SetupModes";

function Setting({ id, title, intro, children, tone }: { id: string; title: string; intro: string; children: ReactNode; tone?: "danger" }) {
  return (
    <section id={id} className={tone === "danger" ? "panel setting panel--danger" : "panel setting"} aria-labelledby={`${id}-heading`}>
      <div className="setting__intro">
        <h2 id={`${id}-heading`} className="section-title">
          {title}
        </h2>
        <p className="muted">{intro}</p>
      </div>
      <div className="setting__body">{children}</div>
    </section>
  );
}

export default function SetupPage() {
  const router = useRouter();
  return (
    <div className="stack">
      <Setting id="about" title="About you and deliveries" intro="How callers hear your name, how the assistant introduces itself, and what delivery riders are told.">
        <ProfileForm />
      </Setting>
      <Setting id="modes" title="Your modes" intro="How much it should take to interrupt you. Change the mode here or from your phone on Try it.">
        <SetupModes />
      </Setting>
      <Setting id="vips" title="Who always gets through" intro="VIPs ring you in Normal and Busy, and leave a message in Do not disturb unless their need reaches the Ring threshold.">
        <Vips hideIntro />
      </Setting>
      <Setting id="reset" title="Reset to demo" intro="Clears everything, reloads the sample contacts and takes you back to onboarding." tone="danger">
        <ResetDemo onReset={() => router.push("/")} />
      </Setting>
    </div>
  );
}
