import { modes, skills } from "./catalog";
import type { Mode, SkillId } from "./catalog";
import type { LocalProfile } from "./demoAccounts";
import { dataAnswer } from "./dataExpert";
import type { DataSelection } from "./dataExpert";

export type ReplyStyle = "brief" | "detail";
export type FileLabel = { id: string; name: string; size: number };
export type Group = { id: string; name: string };
export type ReplyTarget = { turnId: string; excerpt: string };
export type Turn = {
  id: string; question: string; files: FileLabel[]; style: ReplyStyle;
  status: "pending" | "ready" | "stopped"; readyAt: number; answer?: string;
  mode?: Mode; skill?: SkillId; data?: DataSelection;
  reaction?: string; replyTo?: ReplyTarget;
};
export type Chat = { id: string; title: string; group?: string; updated: number; turns: Turn[] };
export type ChatStore = { chats: Chat[]; groups: Group[]; dara: Chat; profile?: LocalProfile };

const key = "daraos-chat-v1";
export const daraId = "dara";
const newDara = (): Chat => ({ id: daraId, title: "Dara", updated: 0, turns: [] });
export const emptyChatStore = (): ChatStore => ({ chats: [], groups: [], dara: newDara() });
export function makeId() {
  if (crypto.randomUUID) return crypto.randomUUID();
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, "0")).join("");
}

export function readLegacyChats(): ChatStore {
  try {
    const raw = window.localStorage.getItem(key);
    if (raw) {
      const saved = JSON.parse(raw) as Partial<ChatStore>;
      if (Array.isArray(saved.chats) && Array.isArray(saved.groups)) {
        return { chats: saved.chats, groups: saved.groups, dara: saved.dara ?? newDara() };
      }
    }
  } catch { /* Private browsing can use the workspace without a saved history. */ }
  return emptyChatStore();
}

export function updateChat(store: ChatStore, id: string, update: (chat: Chat) => Chat): ChatStore {
  if (id === daraId) return { ...store, dara: update(store.dara) };
  return { ...store, chats: store.chats.map(chat => chat.id === id ? update(chat) : chat) };
}

export const starters = [
  { label: "解释一个概念", prompt: "用一个生活中的例子解释复利。", icon: "idea" },
  { label: "整理一段文字", prompt: "帮我写一段简短、礼貌的会议改期说明。", icon: "write" },
  { label: "制定一份计划", prompt: "帮我制定一周的入门阅读计划。", icon: "steps" },
] as const;

export function makeTurn(question: string, files: FileLabel[], style: ReplyStyle, mode?: Mode, skill?: SkillId, data?: DataSelection) {
  const createdAt = Date.now();
  const turn: Turn = { id: makeId(), question, files, style, mode, skill, data, status: "pending", readyAt: sampleReadyTime(createdAt) };
  return { turn, createdAt };
}

export function sampleReadyTime(createdAt = Date.now()) {
  return createdAt + 1300;
}

function exampleReply(turn: Turn) {
  if (turn.mode && turn.mode !== "chat") {
    return `这条消息已记录为「${modes[turn.mode]}」的本地演示。还没有执行工作任务。`;
  }
  if (turn.skill === "data") return dataAnswer(turn.data);
  if (turn.skill) {
    return `已记录「${skills[turn.skill].name}」的选择。当前演示只保存消息和选择，技能服务尚未接入。`;
  }
  const detail = turn.style === "detail";
  if (turn.files.length) {
    return `已在这轮对话中添加 ${turn.files.map(file => file.name).join("、")}。\n\n当前预览只保留文件名和大小。接通服务后，这里可以读取文件内容并按你的问题处理。`;
  }
  if (turn.question.includes("复利")) {
    return "可以把复利想成一棵会长出新枝的树。最早的枝条负责长出叶子，后来长出来的新枝也会继续长叶子。\n\n"
      + "比如把 100 元按每年 10% 存起来，第一年后是 110 元。第二年用 110 元计算利息，变成 121 元。"
      + (detail ? "第三年再用 121 元计算，得到 133.1 元。每次新增的利息也参与下一年的增长，这就是复利。" : "前一年赚到的利息继续参与下一年的计算，就是复利。");
  }
  if (turn.question.includes("改期")) {
    return "大家好，原定的会议需要调整时间。想请大家确认一下，本周四下午三点是否方便？会议议题和链接保持一致。感谢理解。"
      + (detail ? "\n\n如果时间尚未确定，可以先给出两个候选时段，并注明回复截止时间。" : "");
  }
  if (turn.question.includes("计划")) {
    return "可以先试一周，每天留 20 分钟。\n\n1. 周一到周三读同一个主题，每天记一个还没想通的问题。\n2. 周四和周五找一篇不同观点的短文，对比双方依据。\n3. 周末回看笔记，用三句话写下自己现在的理解。"
      + (detail ? "\n\n下周用笔记里最想追问的问题作为新主题，逐步增加阅读量。" : "");
  }
  if (/谢谢|谢了/.test(turn.question)) return "不客气。还有想接着聊的，直接在这里告诉我。";
  return detail
    ? "可以先把问题拆成三个部分：你想达到什么结果、手头有什么信息，以及哪一步最不确定。\n\n你可以先给我一个具体例子，我们沿着它继续。"
    : "收到。你可以补充一点背景，或者告诉我希望得到什么样的结果，我们接着聊。";
}

// Keep this boundary narrow so the workspace can use a chat service later.
export const sampleChat = {
  complete(turn: Turn): Turn {
    return { ...turn, status: "ready", answer: exampleReply(turn) };
  },
};
