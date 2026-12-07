// Every page of the public demo: one shared owner, no login, no real data (Plan 3d).
export const DEMO_WARNING =
  "Demo only — don't enter real personal data. Everyone using this link shares the same owner, calls and contacts.";
export const REAL_DATA_REMINDER = "Demo: use made-up names and numbers only; everyone can see them.";

export function DemoBanner() {
  return (
    <p role="note" className="demo-banner">
      {DEMO_WARNING}
    </p>
  );
}
