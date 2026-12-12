import { useEffect, useState } from "react";
import { convPath } from "./harnessClient";
import type { Conversation, HarnessClient, Page } from "./harnessClient";
import { SettingsGroup, SettingsRow } from "./HarnessSettingsLayout";

function archivePath(before?: string) {
  const query = new URLSearchParams({ archived: "true", limit: "20" });
  if (before) query.set("before", before);
  return "/conversations?" + query;
}

export function HarnessArchivedSettings({ client, onRestore }: {
  client: HarnessClient;
  onRestore: () => Promise<void>;
}) {
  const [archived, setArchived] = useState<Page<Conversation>>();
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  useEffect(() => {
    const ctrl = new AbortController();
    void client.get<Page<Conversation>>(archivePath(), ctrl.signal)
      .then(page => { if (!ctrl.signal.aborted) setArchived(page); })
      .catch(problem => { if (!ctrl.signal.aborted) setError(String(problem)); })
      .finally(() => { if (!ctrl.signal.aborted) setLoading(false); });
    return () => ctrl.abort();
  }, [client]);

  async function read(before?: string) {
    setLoading(true);
    setError("");
    setNotice("");
    try {
      const page = await client.get<Page<Conversation>>(archivePath(before));
      setArchived(previous => {
        if (!before || !previous) return page;
        const present = new Set(previous.items.map(item => item.id));
        return { ...page, items: [...previous.items, ...page.items.filter(item => !present.has(item.id))] };
      });
    } catch (problem) {
      setError(String(problem));
    } finally {
      setLoading(false);
    }
  }

  async function restore(conversation: Conversation) {
    setLoading(true);
    setError("");
    setNotice("");
    try {
      await client.write(convPath(conversation.id), "PATCH", { archived: false });
      setArchived(previous => previous && {
        ...previous, items: previous.items.filter(item => item.id !== conversation.id),
      });
      setNotice("已恢复对话");
      await onRestore();
    } catch (problem) {
      setError(String(problem));
    } finally {
      setLoading(false);
    }
  }

  return <SettingsGroup title="归档列表">
    {archived?.items.map(conversation => <SettingsRow key={conversation.id} title={conversation.title}
      controls={<button type="button" className="dara-secondary" disabled={loading}
        aria-label={`恢复对话：${conversation.title}`} onClick={() => void restore(conversation)}>恢复对话</button>} />)}
    {!archived && loading && <p role="status">正在读取已归档对话…</p>}
    {archived && archived.items.length === 0 && !archived.before && <p>暂无已归档对话。</p>}
    {error && <p role="alert">{error}</p>}
    {notice && <p role="status">{notice}</p>}
    <div className="dara-settings-archive-actions">
      <button type="button" className="dara-secondary" disabled={loading} onClick={() => void read()}>刷新归档列表</button>
      {archived?.before && <button type="button" className="dara-secondary" disabled={loading}
        onClick={() => void read(archived.before ?? undefined)}>加载更多</button>}
    </div>
  </SettingsGroup>;
}
