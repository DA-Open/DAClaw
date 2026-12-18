import { memo, useEffect, useMemo, useRef, useState } from "react";
import ReactMarkdown from "react-markdown";
import type { Components } from "react-markdown";
import remarkGfm from "remark-gfm";
import { allowedMermaidSource, allowedMermaidSvg } from "./harnessMermaid";
import { searchLink } from "./harnessSearchLink";
import "./harness-answer-markdown.css";

const mermaidTimeout = 8000;
const diagramUnavailable = "图表无法预览，已保留 Mermaid 源码。";

function markdownLink(url: string) {
  try {
    const target = new URL(url, window.location.href);
    if ((target.protocol === "https:" || target.protocol === "http:") && !target.username && !target.password) return url;
  } catch {
    // Invalid links remain readable text.
  }
  return undefined;
}

type Preview = { source: string; dark: boolean; url?: string; unavailable?: string };

function MermaidPreview({ source, dark }: { source: string; dark: boolean }) {
  const container = useRef<HTMLDivElement>(null);
  const [preview, setPreview] = useState<Preview>();
  const allowed = allowedMermaidSource(source);

  useEffect(() => {
    if (!allowed) return;
    let worker: Worker | undefined;
    let timer: number | undefined;
    let url: string | undefined;
    let settled = false;

    function finish(result: Pick<Preview, "url" | "unavailable">) {
      if (settled) return;
      settled = true;
      window.clearTimeout(timer);
      worker?.terminate();
      setPreview({ source, dark, ...result });
    }
    function start() {
      try {
        worker = new Worker(new URL("./harnessMermaid.worker.ts", import.meta.url), { type: "module" });
        worker.onmessage = ({ data }: MessageEvent<{ svg?: string }>) => {
          if (settled) return;
          const svg = data?.svg;
          if (typeof svg !== "string" || !allowedMermaidSvg(svg)) {
            finish({ unavailable: diagramUnavailable });
            return;
          }
          url = URL.createObjectURL(new Blob([svg], { type: "image/svg+xml" }));
          finish({ url });
        };
        worker.onerror = () => finish({ unavailable: diagramUnavailable });
        timer = window.setTimeout(() => finish({ unavailable: "图表渲染超时，已保留 Mermaid 源码。" }), mermaidTimeout);
        worker.postMessage({ source, dark });
      } catch {
        finish({ unavailable: diagramUnavailable });
      }
    }
    const observer = typeof IntersectionObserver === "undefined" ? undefined : new IntersectionObserver(entries => {
      if (!entries.some(entry => entry.isIntersecting)) return;
      observer?.disconnect();
      start();
    }, { rootMargin: "160px" });
    if (observer && container.current) observer.observe(container.current);
    else start();
    return () => {
      settled = true;
      observer?.disconnect();
      window.clearTimeout(timer);
      worker?.terminate();
      if (url) URL.revokeObjectURL(url);
    };
  }, [source, dark, allowed]);

  const current = preview?.source === source && preview.dark === dark ? preview : undefined;
  return <div ref={container} className="dara-mermaid-preview">
    {current?.url ? <img src={current.url} alt="Mermaid 图表" decoding="async" onError={() => {
      if (current.url) URL.revokeObjectURL(current.url);
      setPreview({ source, dark, unavailable: diagramUnavailable });
    }} /> : <>
      {(!allowed || current?.unavailable) && <p role="status">
        {!allowed ? "此图表未启用预览，已保留 Mermaid 源码。" : current?.unavailable}
      </p>}
      <pre aria-label="Mermaid 源码"><code>{source}</code></pre>
    </>}
  </div>;
}

export default memo(function HarnessAnswerMarkdown({ text, dark, search = false }: { text: string; dark: boolean; search?: boolean }) {
  const components = useMemo<Components>(() => ({
      a: ({ children, href }) => {
        if (!href) return <span>{children}</span>;
        const external = search || new URL(href, window.location.href).origin !== window.location.origin;
        return <a href={href} target={external ? "_blank" : undefined}
          rel="noopener noreferrer" referrerPolicy="no-referrer">{children}</a>;
      },
      img: ({ alt }) => <span>{alt ? "[图片：" + alt + "]" : "[图片]"}</span>,
      pre: ({ node, children }) => {
        const code = node?.children[0];
        if (code?.type === "element" && code.tagName === "code" &&
          Array.isArray(code.properties.className) && code.properties.className.includes("language-mermaid")) {
          const source = code.children.map(child => child.type === "text" ? child.value : "").join("");
          return <MermaidPreview source={source.replace(/\n$/, "")} dark={dark} />;
        }
        return <pre>{children}</pre>;
      },
      table: ({ children }) => <div className="dara-markdown-table" tabIndex={0} role="region" aria-label="Markdown 表格">
        <table>{children}</table>
      </div>,
  }), [dark, search]);
  return <div className="dara-answer-markdown"><ReactMarkdown skipHtml remarkPlugins={[remarkGfm]}
    urlTransform={(url, key) => {
      if (key === "href") return search ? searchLink(url)?.href : markdownLink(url);
    }}
    components={components}>{text}</ReactMarkdown></div>;
});
