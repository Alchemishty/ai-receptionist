"use client";
// Deliveries (redesign spec §6, step 4): where riders leave things and what they often ask.
import type { ProfileBody } from "@/api/onboarding";

export function Deliveries({ profile, onChange }: { profile: ProfileBody; onChange: (profile: ProfileBody) => void }) {
  return (
    <div className="form-grid">
      <label className="field">
        <span>Where to leave things</span>
        <textarea value={profile.delivery_instructions} maxLength={200} rows={3} onChange={(event) => onChange({ ...profile, delivery_instructions: event.target.value })} />
      </label>
      <label className="field">
        <span>What riders often ask</span>
        <textarea value={profile.delivery_faq} maxLength={2000} rows={3} onChange={(event) => onChange({ ...profile, delivery_faq: event.target.value })} />
      </label>
      <p className="muted">
        Riders get these answers without bothering you. This is the one thing it shares about where you live. An OTP, or a question these
        don&apos;t answer, comes to you.
      </p>
    </div>
  );
}
