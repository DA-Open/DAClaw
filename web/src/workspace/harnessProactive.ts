export const schedules: Record<string, string> = {
  "": "数据版本变化时检查", "0 */4 * * *": "每 4 小时巡检", "0 */6 * * *": "每 6 小时巡检", "0 1 * * *": "每日北京时间 09:00 巡检",
};

const deliveryLabels: Record<string, string> = {
  succeeded: "飞书已接收，阅读状态未知",
  pending: "正在等待投递结果",
  failed: "投递失败",
  not_requested: "未选择飞书投递",
  silent: "未触发飞书投递",
  not_sent: "未发出，请核对个人绑定与收件权限",
  suppressed: "已取消投递",
  denied: "投递权限已失效",
  deduplicated: "已去除重复投递",
  unknown: "等待核对飞书回执",
  manual_confirmation_required: "自动重试已停止，需要人工核对",
};

export function feishuDeliveryLabel(status: string) {
  return deliveryLabels[status] ?? "投递状态未知";
}

const watchCheckReasons = new Map([
  ["source_changed", "来源版本有变化"],
  ["new_version", "检测到新的数据版本"],
  ["window_changes", "检查时段内有变化"],
  ["paused", "关注或主动服务当前已暂停"],
  ["unchanged_source", "来源版本没有变化"],
  ["unchanged_fingerprint", "数据内容没有变化"],
  ["baseline_ended", "分析基线已失效，可重新分析后建立关注"],
  ["subscription_inactive", "关注已到期或取消"],
  ["resource_permission_revoked", "来源访问权限已变更"],
  ["source_not_in_baseline", "来源未纳入分析基线"],
  ["source_revision_superseded", "已有更新的来源版本"],
  ["source_revision_already_admitted", "该来源版本已经安排检查"],
  ["version_already_succeeded", "该数据版本已完成检查"],
  ["initial_source_version", "已登记来源的初始版本"],
  ["source_version_missing", "等待来源版本就绪"],
  ["no_changes", "检查时段内没有变化"],
  ["subscription_busy", "已有检查任务在进行"],
  ["daily_budget", "已达到当日检查额度"],
  ["scope_capacity", "当前检查任务较多"],
  ["subscription_no_longer_matches", "当前条件已不符合关注规则"],
  ["upstream_transform_pending", "等待上游清洗完成"],
  ["upstream_transform_failed", "上游清洗失败，请查看数据任务"],
]);

export function watchCheckReason(reason?: string | null) {
  return reason ? watchCheckReasons.get(reason) : undefined;
}
