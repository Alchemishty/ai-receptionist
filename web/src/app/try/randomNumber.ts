// A random unknown caller (redesign spec §7): an Indian mobile number that isn't a saved contact.
const MAX_ATTEMPTS = 50;

/** `+91` and ten digits starting 6–9 (a valid Indian mobile), never one of `savedE164`. */
export function randomUnknownNumber(savedE164: ReadonlySet<string>, random: () => number = Math.random): string {
  for (let attempt = 0; attempt < MAX_ATTEMPTS; attempt += 1) {
    const first = 6 + Math.floor(random() * 4);
    let rest = "";
    for (let digit = 0; digit < 9; digit += 1) rest += String(Math.floor(random() * 10));
    const number = `+91${first}${rest}`;
    if (!savedE164.has(number)) return number;
  }
  throw new Error(`randomUnknownNumber: no unsaved number after ${MAX_ATTEMPTS} tries`);
}

const INDIAN_MOBILE = /^\+91([6-9]\d{4})(\d{5})$/;

/** "+91 98200 41177": how a phone shows an Indian mobile. Other numbers are left as they are. */
export function formatIndianNumber(numberE164: string): string {
  const match = INDIAN_MOBILE.exec(numberE164);
  return match ? `+91 ${match[1]} ${match[2]}` : numberE164;
}

/** The number a person would ring: the first mobile, else the first number (a landline). */
export function preferredNumber(numbersE164: readonly string[]): string | undefined {
  return numbersE164.find((number) => INDIAN_MOBILE.test(number)) ?? numbersE164[0];
}
