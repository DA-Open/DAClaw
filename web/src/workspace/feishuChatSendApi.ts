import { useEffect, useMemo, useState } from "react";
import { convPath, HarnessError, pathId, type HarnessClient } from "./harnessClient";

type SendStatus = "pending_confirmation" | "sending" | "succeeded" | "failed" | "unknown" | "cancelled" | "expired" | "revoked";

export type FeishuSend = {
  id: string;
  conversation_id: string;
  text: string;
  target: { bot_name: string; recipient_label: string };
  status: SendStatus;
  receipt_ref: string | null;
  reason: string | null;
  created_at: string;
  updated_at: string;
  expires_at: string;
  confirmation_token: string | null;
};

export type FeishuDraft = { text: string; original?: string; record?: FeishuSend; busy?: boolean; error?: string };

export type SendPage = { items: FeishuSend[]; before: string | null; available: boolean; unavailable_reason: string | null };

export function explicitFeishuText(text: string) {
  const command = /^给飞书(?:发送|发)([\s\S]*)$/.exec(text.trimStart());
  if (!command) return undefined;
  const tail = command[1];
  const delimited = /^[：:]/.test(tail);
  const body = delimited ? tail.slice(1) : tail.trimStart();
  const question = /[？?]|(?:吗|么|可不可以)\s*[。！!]*$/u.test(body);
  const vague = /^(?:什么|哪些|怎么|如何|能不能|可以|了没|过吗|了吗|消息|信息|一条|一封|一下|给|把|[，。、“‘"'「『])/u.test(body);
  if (!body.trim() || !delimited && (question || vague)) return undefined;
  return body;
}

export const sendPath = (cid: string) => convPath(cid) + "/feishu-sends";

export function createFeishuPreview(client: HarnessClient, cid: string, text: string, request: string, signal: AbortSignal) {
  return client.write<FeishuSend>(sendPath(cid), "POST", { text }, request, signal);
}

type HistoryRead = { scope: object; page?: SendPage; error?: boolean };

export function useFeishuHistory(client: HarnessClient, cid: string | undefined, refresh: number, historyVersion = 0) {
  const scope = useMemo(() => ({ client, cid, historyVersion }), [client, cid, historyVersion]);
  const [paging, setPaging] = useState<{ scope: object; cursor?: string }>();
  const before = paging?.scope === scope ? paging.cursor : undefined;
  const query = useMemo(() => ({ scope, before }), [scope, before]);
  const [last, setLast] = useState<HistoryRead>();
  const [retry, setRetry] = useState(0);
  useEffect(() => {
    const { scope: { client, cid }, before } = query;
    if (!cid) return;
    const controller = new AbortController();
    let poll: number | undefined;
    let running = false;
    async function load() {
      if (!cid || controller.signal.aborted || running) return;
      running = true;
      window.clearTimeout(poll);
      try {
        const path = sendPath(cid) + (before ? "?before=" + pathId(before) : "");
        const page = await client.get<SendPage>(path, controller.signal);
        if (controller.signal.aborted) return;
        setLast({ scope: query, page });
        if (page.items.some(row => row.status === "sending")) poll = window.setTimeout(() => void load(), 2500);
      } catch (problem) {
        const denied = problem instanceof HarnessError && [401, 403, 404].includes(problem.status);
        if (!controller.signal.aborted) setLast(previous => ({
          scope: query, page: !denied && previous?.scope === query ? previous.page : undefined, error: true,
        }));
      } finally {
        running = false;
      }
    }
    void load();
    const focus = () => void load();
    window.addEventListener("focus", focus);
    return () => {
      controller.abort();
      window.clearTimeout(poll);
      window.removeEventListener("focus", focus);
    };
  }, [query, refresh, retry]);

  const result = last?.scope === query ? last : undefined;
  return {
    items: result?.page?.items ?? [],
    error: result?.error,
    before: result?.page?.before,
    isOlder: !!before,
    older: () => setPaging({ scope, cursor: result?.page?.before ?? undefined }),
    latest: () => setPaging({ scope }),
    reload: () => setRetry(current => current + 1),
  };
}
