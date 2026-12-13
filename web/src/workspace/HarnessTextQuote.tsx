import { FileText, X } from "lucide-react";
import { Dialog } from "./components";
import { HarnessLocalFolderEditor } from "./HarnessLocalFolderEditor";
import type { HarnessClient } from "./harnessClient";

import type { TextQuote } from "./harnessTextQuoteData";

export function TextQuotePreview({ quote, blocked, waiting, canSave, busy, remove, retry, save }: {
  quote: TextQuote; blocked: boolean; waiting: boolean; canSave: boolean; busy: boolean;
  remove: () => void; retry: () => void; save: () => void;
}) {
  return <section aria-label="文本文件引用" className="dara-text-quote">
    <div className="dara-harness-row">
      <FileText size={16} aria-hidden="true" /><strong>{quote.name}</strong>
      {!waiting && <button type="button" className="dara-icon" aria-label="移除文本引用"
        disabled={busy} onClick={remove}><X size={16} aria-hidden="true" /></button>}
    </div>
    <p>{waiting ? "发送结果待确认。重试会沿用原会话、内容和请求编号。" : "只在本机预览，尚未发送。发送后将进入会话历史。"}</p>
    <details open><summary>文件正文</summary><pre>{quote.text}</pre></details>
    {blocked && <p role="status">文本引用需单独发送。请清除选中的表、图片、技能、回复或目录上下文。</p>}
    {waiting
      ? <button type="button" className="dara-secondary" disabled={busy || blocked} onClick={retry}>重试同一条消息</button>
      : canSave && <button type="button" className="dara-secondary" disabled={busy} onClick={save}>另存到当前项目</button>}
  </section>;
}

export function ConfirmTextQuote({ message, close, send }: { message: string; close: () => void; send: () => void }) {
  return <Dialog title="确认发送文本引用" close={close}>
    <div className="dara-harness-settings-body dara-text-quote">
      <p>下面的完整内容将发送到服务端并保存在当前会话历史中。</p>
      <pre aria-label="将发送的完整消息">{message}</pre>
      <div className="dara-harness-row">
        <button type="button" className="dara-secondary" onClick={close}>返回修改</button>
        <button type="button" className="dara-primary" onClick={send}>确认发送</button>
      </div>
    </div>
  </Dialog>;
}

export function SaveTextQuote({ client, project, quote, close }: {
  client: HarnessClient; project: string; quote: TextQuote; close: () => void;
}) {
  return <Dialog title="将文本另存到当前项目" close={close}>
    <div className="dara-harness-settings-body dara-text-quote">
      <p>从预览复制「{quote.name}」到当前项目的根目录。请输入新的 TXT 或 MD 文件名。</p>
      <HarnessLocalFolderEditor client={client} projectId={project} directory="" checkingPreview={false}
        copyText={quote.text} />
    </div>
  </Dialog>;
}
