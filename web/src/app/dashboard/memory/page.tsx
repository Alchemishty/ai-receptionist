import type { Metadata } from "next";

import { BlockedSection } from "@/app/memory/BlockedSection";
import { ContactsSection } from "@/app/memory/ContactsSection";
import { NumbersSection } from "@/app/memory/NumbersSection";
import { RulesSection } from "@/app/memory/RulesSection";

export const metadata: Metadata = { title: "Rules & memory · Receptionist" };

export default function MemoryPage() {
  return (
    <div className="stack">
      <section id="rules" className="panel">
        <h2 className="section-title">Your rules</h2>
        <RulesSection />
      </section>
      <section id="blocked" className="panel">
        <h2 className="section-title">Blocked numbers</h2>
        <BlockedSection />
      </section>
      <section id="contacts" className="panel">
        <h2 className="section-title">Contacts</h2>
        <ContactsSection />
      </section>
      <section id="numbers" className="panel">
        <h2 className="section-title">Numbers it remembers</h2>
        <NumbersSection />
      </section>
    </div>
  );
}
