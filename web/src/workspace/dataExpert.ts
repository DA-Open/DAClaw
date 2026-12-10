export type DataSelection =
  | { kind: "demo"; name: string }
  | { kind: "catalog" | "file"; name: string };

export const demoTable: DataSelection = { kind: "demo", name: "演示订单表" };

const demoRows = [
  { shop: "城东", state: "完成", amount: 180 },
  { shop: "城东", state: "完成", amount: 220 },
  { shop: "城西", state: "完成", amount: 120 },
  { shop: "城西", state: "完成", amount: 150 },
  { shop: "城西", state: "取消", amount: 100 },
  { shop: "城北", state: "完成", amount: 90 },
] as const;

export const demoQuestion = "汇总已完成订单的门店收入与整体客单价";
export const demoSource = "内置合成订单表。按固定示例口径计算，仅用于演示流程。";

// DE filters cancelled orders and groups the remaining rows by shop.
const byShop = new Map<string, { shop: string; orders: number; revenue: number }>();
for (const row of demoRows) {
  if (row.state === "取消") continue;
  const entry = byShop.get(row.shop) ?? { shop: row.shop, orders: 0, revenue: 0 };
  entry.orders += 1;
  entry.revenue += row.amount;
  byShop.set(row.shop, entry);
}
const grouped = [...byShop.values()].sort((a, b) => b.revenue - a.revenue);

// DA rolls up the structured DE output. The same numbers drive all four previews.
const orders = grouped.reduce((total, row) => total + row.orders, 0);
const revenue = grouped.reduce((total, row) => total + row.revenue, 0);
export const demoResults = { grouped, rawCount: demoRows.length, orders, revenue, average: revenue / orders };

export const dataArtifacts = {
  lineage: "血缘图",
  table: "结构化表",
  report: "HTML 报告",
  dashboard: "仪表板",
} as const;
export type DataArtifact = keyof typeof dataArtifacts;

export function dataAnswer(table?: DataSelection) {
  if (table?.kind === "demo") return `内置合成订单表中，已完成订单共 ${orders} 单，总收入 ${revenue} 元，整体客单价 ${demoResults.average} 元。DE 排除取消订单并按门店汇总，DA 以完成订单收入除以完成订单数。结果按固定示例口径计算，产物在本轮回复末尾。`;
  return table ? `已记录选中的「${table.name}」。正式 DE → DA 服务尚未接入，本次未读取或分析这张表，也未生成结果产物。可另选演示订单表查看示例流程。`
    : "这轮需要先选择数据表。";
}
