import type { Message } from "./harnessClient";

export function hasWorkspaceContext(item: Message) {
  return Boolean(item.workspace_wait || item.workspace_snapshot || item.workspace_evidence?.length);
}

export function withoutWorkspaceContent(item: Message): Message {
  return { id: item.id, kind: item.kind, position: item.position, version: item.version,
    reply_to: item.reply_to, status: "unavailable" };
}
