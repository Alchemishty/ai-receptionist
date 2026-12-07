// Times cross the API as UTC ISO 8601; the web app shows them in IST (L28).

const IST_FORMAT = new Intl.DateTimeFormat("en-IN", {
  timeZone: "Asia/Kolkata",
  day: "2-digit",
  month: "short",
  year: "numeric",
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
  hourCycle: "h23",
});

// An explicit offset is required: without one, Date reads the string as browser-local time.
const ISO_WITH_OFFSET = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:\d{2})$/i;

/** "2026-11-16T08:35:09Z" -> "16 Nov 2026, 14:05:09 IST". Throws RangeError naming bad input. */
export function formatIst(iso: string): string {
  const instant = new Date(iso);
  if (!ISO_WITH_OFFSET.test(iso) || Number.isNaN(instant.getTime())) {
    throw new RangeError(`formatIst: ${JSON.stringify(iso)} is not an ISO 8601 timestamp with an offset`);
  }
  const parts = new Map(IST_FORMAT.formatToParts(instant).map((part) => [part.type, part.value]));
  const part = (type: Intl.DateTimeFormatPartTypes): string => {
    const value = parts.get(type);
    if (value === undefined) throw new RangeError(`formatIst: no ${type} in the IST format`);
    return value;
  };
  return `${part("day")} ${part("month")} ${part("year")}, ${part("hour")}:${part("minute")}:${part("second")} IST`;
}
