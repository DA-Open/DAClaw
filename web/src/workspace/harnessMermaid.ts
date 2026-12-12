const maxSourceLength = 12_000;
const maxSvgLength = 1_000_000;
const svgNamespace = "http://www.w3.org/2000/svg";
const diagramStart = /^(?:graph|flowchart|sequenceDiagram|stateDiagram(?:-v2)?|classDiagram|erDiagram|xychart-beta)\b/i;
const resourceSyntax = /\b(?:https?|ftp|file|data|javascript|blob)\s*:\s*|\burl\s*\(|@import\b/i;
const svgActiveElements = new Set([
  "a", "script", "foreignobject", "image", "iframe", "object", "embed", "feimage",
  "set", "animate", "animatemotion", "animatetransform", "discard",
]);

export function allowedMermaidSource(source: string) {
  if (!source || source.length > maxSourceLength || source.split("\n").length > 220) return false;
  const first = source.split("\n").find(line => line.trim() && !line.trimStart().startsWith("%%"));
  return !!first && diagramStart.test(first.trimStart()) &&
    !/%%\s*\{|<\/?[a-z][\w:-]*(?=[\s/>])/i.test(source) &&
    !/(?:^|[\n;])\s*(?:click|links?|callback|icon)\b/i.test(source) &&
    !resourceSyntax.test(source);
}

function hasOutsideResource(text: string) {
  if (/@import\b/i.test(text)) return true;
  for (const match of text.matchAll(/\burl\s*\(([^)]*)\)/gi)) {
    const target = match[1].trim().replace(/^(['"])(.*)\1$/, "$2");
    if (!/^#[\w:.-]+$/.test(target)) return true;
  }
  return false;
}

export function allowedMermaidSvg(source: string) {
  if (source.length > maxSvgLength || /<!DOCTYPE|<!ENTITY/i.test(source)) return false;
  const parsed = new DOMParser().parseFromString(source, "image/svg+xml");
  const root = parsed.documentElement;
  if (root.localName !== "svg" || root.namespaceURI !== svgNamespace ||
    [...parsed.childNodes].some(node => node.nodeType === Node.PROCESSING_INSTRUCTION_NODE)) return false;
  for (const element of [root, ...root.querySelectorAll("*")]) {
    const tag = element.localName.toLowerCase();
    if (element.namespaceURI !== svgNamespace || svgActiveElements.has(tag) ||
      (tag === "style" && hasOutsideResource(element.textContent ?? ""))) return false;
    for (const attribute of element.attributes) {
      const name = attribute.localName.toLowerCase();
      if (name.startsWith("on") || name === "src" || name === "base" ||
        (name === "href" && !/^#[\w:.-]+$/.test(attribute.value)) ||
        hasOutsideResource(attribute.value)) return false;
    }
  }
  return true;
}
