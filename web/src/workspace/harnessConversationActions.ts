import { pathId, type HarnessClient } from "./harnessClient";

export function copyPrivateConversationLink(conversationId: string) {
  const url = new URL("/chat/" + pathId(conversationId), window.location.origin);
  return navigator.clipboard.writeText(url.href);
}

export function copyConversationTitle(title: string) {
  return navigator.clipboard.writeText(title);
}

export async function copyRecentConversationText(client: HarnessClient, conversationId: string) {
  const text = client.exportConversation(conversationId);
  if (typeof ClipboardItem === "function" && typeof navigator.clipboard.write === "function") {
    await navigator.clipboard.write([
      new ClipboardItem({ "text/plain": text.then(value => new Blob([value], { type: "text/plain" })) }),
    ]);
  } else {
    await navigator.clipboard.writeText(await text);
  }
}

export async function exportRecentConversationMarkdown(client: HarnessClient, conversationId: string) {
  const text = await client.exportConversation(conversationId);
  const url = URL.createObjectURL(new Blob([text], { type: "text/markdown;charset=UTF-8" }));
  const download = document.createElement("a");
  download.href = url;
  const title = text.split("\n", 1)[0].replace(/^#\s+/, "");
  const name = title.replace(/[<>:"/\\|?*\u0000-\u001f]/g, " ").trim().slice(0, 64) || "DaraOS";
  download.download = name + "－最近25条消息.md";
  document.body.append(download);
  download.click();
  download.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}
