const monthFormat = new Intl.DateTimeFormat("en-US", { month: "short", year: "numeric", timeZone: "UTC" });
const dateFormat = new Intl.DateTimeFormat("en-US", { month: "short", day: "numeric", year: "numeric", timeZone: "UTC" });
const dateTimeFormat = new Intl.DateTimeFormat("en-GB", {
  day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit", timeZone: "UTC",
});

export function macroMonth(value: string) {
  return monthFormat.format(new Date(value));
}

export function macroDate(value: string) {
  return dateFormat.format(new Date(value));
}

export function macroDateTime(value: Date) {
  return `${dateTimeFormat.format(value)} UTC`;
}

export function macroValue(value: string | null, unit: string) {
  if (value === null) return "Unavailable";
  const formatted = Number(value).toLocaleString("en-US", {
    minimumFractionDigits: unit === "USD/hour" ? 2 : 0, maximumFractionDigits: 2,
  });
  if (unit === "%") return `${formatted}%`;
  if (unit === "USD/hour") return `$${formatted}`;
  if (unit === "thousand jobs" || unit === "thousand positions") return `${formatted}\u00a0k`;
  return `${formatted} ${unit}`;
}
