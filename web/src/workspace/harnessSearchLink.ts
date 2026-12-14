// Apply the same link policy to the source list and to inline search citations.
export function searchLink(value: string) {
  if (typeof value !== "string" || !/^https:\/\/[^/?#]/i.test(value) || /[\s\\]/.test(value)) return;
  try {
    const url = new URL(value);
    if (url.protocol === "https:" && !url.username && !url.password) return url;
  } catch {
    // Keep an invalid reference readable, without navigating.
  }
}
