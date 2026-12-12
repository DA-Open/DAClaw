import { renderMermaidSVG } from "beautiful-mermaid";

const rendererFontImport = /@import url\('https:\/\/fonts\.googleapis\.com\/css2\?family=[^'\r\n]*'\);/g;

self.addEventListener("message", ({ data }: MessageEvent<{ source: string; dark: boolean }>) => {
  try {
    const { source, dark } = data;
    // beautiful-mermaid 1.1.3's ELK shim reassigns Worker self. Keep a writable
    // shadow while the document sentinel selects ELK's synchronous JS path.
    const originalSelf = Object.getOwnPropertyDescriptor(globalThis, "self");
    Object.defineProperty(globalThis, "self", { value: globalThis, writable: true, configurable: true });
    Object.defineProperty(globalThis, "document", { value: {}, configurable: true });
    let svg: string;
    try {
      svg = renderMermaidSVG(source, {
        bg: dark ? "#24212d" : "#ffffff",
        fg: dark ? "#f3effa" : "#231e2e",
        accent: dark ? "#b2a1ff" : "#5340ce",
        line: dark ? "#a79db6" : "#655e74",
        font: "Segoe UI, Microsoft YaHei UI, PingFang SC, sans-serif",
      });
    } finally {
      Reflect.deleteProperty(globalThis, "document");
      if (originalSelf) Object.defineProperty(globalThis, "self", originalSelf);
      else Reflect.deleteProperty(globalThis, "self");
    }
    // The renderer emits a web-font import. The preview uses local font fallbacks.
    self.postMessage({ svg: svg.replace(rendererFontImport, "") });
  } catch {
    self.postMessage({});
  }
});
