import { AudioLines, Clapperboard, Database, Images, Music2, PenLine, Presentation } from "lucide-react";

export const skills = {
  data: { name: "数据专家", icon: Database },
  video: { name: "视频生成", icon: Clapperboard },
  writing: { name: "帮我写作", icon: PenLine },
  image: { name: "图片生成", icon: Images },
  music: { name: "音乐生成", icon: Music2 },
  transcription: { name: "录音转写", icon: AudioLines },
  presentation: { name: "PPT 生成", icon: Presentation },
};

export type SkillId = keyof typeof skills;
export const skillOrder = Object.keys(skills) as SkillId[];
export const defaultSkills = skillOrder.filter(id => id !== "presentation");

export const modes = {
  chat: "对话",
  desktop: "工作任务 · 本地电脑",
  cloud: "工作任务 · 云电脑",
};
export type Mode = keyof typeof modes;
