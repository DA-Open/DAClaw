import { useEffect, useRef, useState } from "react";
import { convPath, HarnessError, pathId } from "./harnessClient";
import { hasWorkspaceContext, withoutWorkspaceContent } from "./harnessWorkspaceProjection";
import type { Conversation, HarnessClient, Message, Timeline } from "./harnessClient";

export function messageAnchor(pathname: string, search: string) {
  if (!/^\/chat\/[A-Za-z0-9_-]{1,128}$/.test(pathname)) return undefined;
  const message = new URLSearchParams(search).get("message");
  return message && /^[A-Za-z0-9_:-]{1,128}$/.test(message) ? message : undefined;
}

export function daraMessagePath(message: string) { return "/chat/dara?message=" + pathId(message); }

type Located = { key: string; conversation?: Conversation; result?: Timeline; error?: string; retryable?: boolean; moreError?: string; expanded?: boolean };
const recheckMs = 12000;
const missing = "这条消息已清除、删除或不再可访问。";

export function useHistoricalMessage(client: HarnessClient, conversation: string | undefined, anchor: string | undefined,
  historyVersion = 0) {
  const [view, setView] = useState<Located>();
  const [revision, setRevision] = useState(0);
  const [loading, setLoading] = useState(false);
  const paging = useRef<AbortController | undefined>(undefined);
  const expandedView = useRef(view);
  useEffect(() => { expandedView.current = view; }, [view]);
  const key = anchor && conversation ? conversation + "/" + anchor + "/" + historyVersion : undefined;
  const current = view?.key === key ? view : undefined;

  useEffect(() => {
    if (!key || !conversation || !anchor) { setView(undefined); return; }
    const viewKey = key;
    const conversationPath = convPath(conversation);
    const controller = new AbortController();
    const url = conversationPath + "/messages?limit=21&around=" + pathId(anchor);
    let detail: Conversation | undefined;
    let reading = false;
    let denied = false;

    function invalidate() {
      denied = true;
      paging.current?.abort();
      paging.current = undefined;
      setLoading(false);
      setView({ key: viewKey, error: missing });
    }

    async function read() {
      if (reading || denied || controller.signal.aborted) return;
      reading = true;
      try {
        const result = await client.get<Timeline>(url, controller.signal);
        if (controller.signal.aborted) return;
        const exact = result.items.find(item => item.id === anchor);
        if (!exact || exact.status === "unavailable" || result.reset || (result.anchor_id && result.anchor_id !== anchor)) {
          invalidate();
          return;
        }
        detail ??= await client.get<Conversation>(conversationPath, controller.signal);
        if (controller.signal.aborted) return;
        const oldest = result.items[0].position;
        const previousView = expandedView.current;
        const olderDevices = previousView?.key === viewKey && previousView.expanded
          ? previousView.result?.items.filter(item => item.position < oldest && hasWorkspaceContext(item)) ?? [] : [];
        const checked = new Map<string, Message>();
        // The anchor read cannot cover earlier pages already open in this view.
        for (let start = 0; start < olderDevices.length && !controller.signal.aborted; start += 4) {
          await Promise.all(olderDevices.slice(start, start + 4).map(async original => {
            try {
              const rows = await client.get<Timeline>(conversationPath + "/messages?limit=3&around=" + pathId(original.id), controller.signal);
              checked.set(original.id, rows.items.find(item => item.id === original.id) ?? withoutWorkspaceContent(original));
            } catch {
              checked.set(original.id, withoutWorkspaceContent(original));
            }
          }));
        }
        if (controller.signal.aborted) return;
        setView(previous => {
          if (previous?.key !== viewKey || !previous.expanded || !previous.result) {
            return { key: viewKey, result, conversation: detail };
          }
          const older = previous.result.items.filter(item => item.position < oldest).map(item => checked.get(item.id) ?? item);
          return {
            ...previous, conversation: detail, error: undefined, retryable: undefined,
            result: { ...result, before: previous.result.before, items: [...older, ...result.items] },
          };
        });
      } catch (problem) {
        if (controller.signal.aborted) return;
        if (problem instanceof HarnessError && [401, 403, 404].includes(problem.status)) invalidate();
        else setView(previous => ({
          ...(previous?.key === viewKey ? previous : { key: viewKey }),
          error: problem instanceof Error ? problem.message : "暂时无法定位这条消息。", retryable: true,
        }));
      } finally {
        reading = false;
      }
    }

    function recheck() { if (!document.hidden) void read(); }
    setView(undefined);
    void read();
    const timer = window.setInterval(recheck, recheckMs);
    window.addEventListener("focus", recheck);
    document.addEventListener("visibilitychange", recheck);
    return () => {
      controller.abort();
      paging.current?.abort();
      paging.current = undefined;
      setLoading(false);
      window.clearInterval(timer);
      window.removeEventListener("focus", recheck);
      document.removeEventListener("visibilitychange", recheck);
    };
  }, [client, conversation, anchor, key, revision]);

  async function more() {
    const before = current?.result?.before;
    if (!before || !key || !conversation || paging.current) return;
    const controller = new AbortController();
    paging.current = controller; setLoading(true);
    try {
      const url = convPath(conversation) + "/messages?limit=30&before=" + pathId(before);
      const older = await client.get<Timeline>(url, controller.signal);
      if (controller.signal.aborted) return;
      setView(value => {
        if (value?.key !== key || !value.result) return value;
        const items = [...new Map([...older.items, ...value.result.items].map(item => [item.id, item])).values()];
        return { ...value, expanded: true, moreError: undefined, result: { ...value.result, before: older.before, items } };
      });
    } catch (problem) {
      if (!controller.signal.aborted) setView(value => value?.key === key ? {
        ...value, moreError: problem instanceof Error ? problem.message : "无法读取更早的消息。",
      } : value);
    } finally {
      if (paging.current === controller) { paging.current = undefined; setLoading(false); }
    }
  }

  return { conversation: current?.conversation, result: current?.result, error: current?.error, retryable: current?.retryable,
    moreError: current?.moreError, loadingMore: loading, more, retry: () => setRevision(value => value + 1) };
}
