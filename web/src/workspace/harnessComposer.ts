import { BarChart3, Database, Globe, Image, PenLine, Table2 } from "lucide-react";

export type SourceKind = "table" | "image";
export type HarnessSkill = { id: string; label: string; enabled: boolean; mode: "analysis" | "transform" | "text" };

const presentations = {
  data_expert: { label: "数据专家", description: "整理表格、分析数据并生成产物", icon: Database },
  table_analysis: { label: "表格分析", description: "查询表格并回答数据问题", icon: Table2 },
  charts: { label: "图表展示", description: "从所选表格生成图表", icon: BarChart3 },
  image_read: { label: "图片解读", description: "根据上传的图片回答问题", icon: Image },
  web_search: { label: "网页搜索", description: "按主题搜索公开网页并附来源", icon: Globe },
  writing: { label: "帮我写作", description: "由会话的文本模型起草和修改文稿", icon: PenLine },
};

export type ComposerSkillId = keyof typeof presentations;
export type ComposerSkill = { id: ComposerSkillId; enabled: boolean } & typeof presentations[ComposerSkillId];

const builtinIds = ["table_analysis", "charts", "image_read", "web_search"] as const;
export const attachmentFormats = { table: ".csv,.tsv,.xlsx,.parquet,.duckdb,.ddb,.sqlite,.sqlite3", image: ".png,.jpg,.jpeg,.webp" };

export function acceptsAttachment(kind: SourceKind, file: File) {
  const extension = file.name.slice(file.name.lastIndexOf(".")).toLowerCase();
  return attachmentFormats[kind].split(",").includes(extension);
}

export function composerSkills(catalog: HarnessSkill[] | undefined): ComposerSkill[] {
  const available = new Map(catalog?.map(skill => [skill.id, skill]));
  return [
    { id: "data_expert", ...presentations.data_expert, enabled: Boolean(available.get("table_analysis")?.enabled && available.get("data_transform")?.enabled) },
    ...builtinIds.flatMap(id => {
      const skill = available.get(id);
      return skill ? [{ id, ...presentations[id], label: skill.label, enabled: skill.enabled }] : [];
    }),
    { id: "writing", ...presentations.writing, enabled: true },
  ];
}

export function sourceKindFor(skill: ComposerSkillId | undefined): SourceKind | undefined {
  if (skill === "image_read") return "image";
  return skill && skill !== "writing" && skill !== "web_search" ? "table" : undefined;
}
