import { useId, useLayoutEffect, useRef, useState } from "react";
import { ArrowLeft, Copy, CornerUpLeft, SmilePlus } from "lucide-react";
import "./message-actions.css";

const groups = [
  { name: "常用", items: [["💗", "喜欢 爱心"], ["👍", "赞 同意"], ["👎", "踩 不赞同"], ["‼️", "重要 感叹"], ["😂", "笑哭"], ["✅", "完成 确认"]] },
  { name: "表情", items: [["😊", "微笑"], ["😁", "开心"], ["🤣", "大笑"], ["🥰", "喜爱"], ["🤔", "思考"], ["🧐", "仔细看看"], ["😮", "惊讶"], ["😅", "汗"], ["😢", "难过"], ["🥹", "感动"], ["😎", "酷"], ["🙃", "倒脸"]] },
  { name: "手势", items: [["👏", "鼓掌"], ["🙌", "太棒了"], ["🙏", "感谢"], ["👌", "好的"], ["🤝", "握手"], ["💪", "加油"]] },
  { name: "标记", items: [["👀", "关注 看看"], ["🔥", "火 热门"], ["🎉", "庆祝"], ["⭐", "星星 收藏"], ["💡", "想法"], ["❓", "疑问"]] },
];

export function MessageActions({ value, onReact, onReply, onCopy }: {
  value?: string; onReact: (emoji: string | undefined) => void; onReply: () => void; onCopy?: () => Promise<void>;
}) {
  const [view, setView] = useState<"quick" | "all" | null>(null);
  const [query, setQuery] = useState("");
  const [copyState, setCopyState] = useState<"copying" | "copied" | "failed">();
  const trigger = useRef<HTMLButtonElement>(null);
  const panel = useRef<HTMLDivElement>(null);
  const search = useRef<HTMLInputElement>(null);
  const id = useId();
  useLayoutEffect(() => {
    const element = panel.current, button = trigger.current;
    if (!view || !element || !button) return;
    if (!element.matches(":popover-open")) element.showPopover();
    const place = () => {
      const a = button.getBoundingClientRect(), b = element.getBoundingClientRect();
      element.style.left = Math.max(8, Math.min(innerWidth - b.width - 8, a.right - b.width)) + "px";
      element.style.top = Math.max(8, Math.min(innerHeight - b.height - 8,
        a.bottom + b.height + 12 <= innerHeight ? a.bottom + 5 : a.top - b.height - 5)) + "px";
    };
    const size = new ResizeObserver(place);
    size.observe(element);
    place();
    if (view === "all") search.current?.focus();
    else element.querySelector("button")?.focus();
    window.addEventListener("resize", place);
    window.addEventListener("scroll", place, true);
    return () => {
      size.disconnect();
      window.removeEventListener("resize", place);
      window.removeEventListener("scroll", place, true);
    };
  }, [view]);

  const choose = (emoji: string) => {
    onReact(value === emoji ? undefined : emoji);
    setView(null);
    trigger.current?.focus();
  };
  const emojiButton = ([emoji, name]: string[]) => <button key={emoji} type="button" title={name}
    aria-label={name} aria-pressed={value === emoji} onClick={() => choose(emoji)}>{emoji}</button>;
  const term = query.trim();
  const matches = groups.map(group => ({ ...group, items: group.items.filter(([emoji, name]) =>
    !term || emoji === term || name.includes(term) || group.name.includes(term)) }));
  async function copy() {
    if (!onCopy) return;
    setCopyState("copying");
    try {
      await onCopy();
      setCopyState("copied");
    } catch {
      setCopyState("failed");
    }
  }
  return <div className="dara-message-actions">
    <button type="button" ref={trigger} className="dara-icon" aria-label={value ? "更改表情反应" : "添加表情反应"}
      title="表情反应" aria-expanded={!!view} aria-haspopup="dialog" aria-controls={view ? id : undefined}
      onClick={() => { setQuery(""); setView(view ? null : "quick"); }}>{value || <SmilePlus size={17} />}</button>
    <button type="button" className="dara-icon" aria-label="回复这条消息" title="回复这条消息" onClick={onReply}><CornerUpLeft size={17} /></button>
    {onCopy && <button type="button" className="dara-icon" aria-label="复制回复 Markdown" title="复制回复 Markdown"
      disabled={copyState === "copying"} onClick={() => { void copy(); }}><Copy size={16} /></button>}
    {onCopy && copyState && <span role="status" className="dara-message-copy-status">
      {copyState === "copying" ? "正在复制…" : copyState === "copied" ? "已复制" : "复制失败，可重试"}
    </span>}
    {view && <div ref={panel} id={id} popover="auto" role="dialog" aria-label="选择表情反应" className="dara-emoji-panel"
      onToggle={event => { if (event.newState === "closed") setView(null); }}>
      {view === "quick" ? <div className="dara-emoji-quick">{groups[0].items.map(emojiButton)}
        <button type="button" aria-label="更多表情" title="更多表情" onClick={() => setView("all")}><SmilePlus size={17} /></button></div>
        : <><div className="dara-emoji-search"><button type="button" aria-label="返回常用表情" onClick={() => setView("quick")}><ArrowLeft size={16} /></button>
          <input ref={search} aria-label="搜索表情" placeholder="搜索表情" value={query} onChange={event => setQuery(event.target.value)} /></div>
          {matches.filter(group => group.items.length).map(group => <section key={group.name}><h3>{group.name}</h3>
            <div className="dara-emoji-grid">{group.items.map(emojiButton)}</div></section>)}
          {!matches.some(group => group.items.length) && <p>没有找到匹配的表情</p>}</>}
    </div>}
  </div>;
}
