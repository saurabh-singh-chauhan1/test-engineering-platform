/**
 * URL slug for a product name: lower case, runs of anything other than a-z and 0-9 become one "-",
 * and no "-" at either end. Returns "item" when nothing is left.
 */
export function slugify(name: string): string {
  const slug = name
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "");
  return slug || "item";
}

/**
 * Shortens `text` to at most `max` characters, ending with "..." when it was cut.
 * Throws a RangeError when `max` is less than 3.
 */
export function truncate(text: string, max: number): string {
  if (max < 3) {
    throw new RangeError("max must be at least 3");
  }
  if (text.length <= max) return text;
  return text.slice(0, max - 3) + "...";
}
