import { NavLink } from "react-router-dom";
import { useI18n } from "@/i18n";

export const offlineEvaluationPath = "/research/evaluations";
export const formalEvaluationPath = offlineEvaluationPath + "/formal";

export function ResearchEvaluationModes() {
  const { locale } = useI18n();
  const zh = locale === "zh";
  return <nav className="dara-research-nav dara-evaluation-modes" aria-label={zh ? "评测模式" : "Evaluation modes"}>
    <NavLink end to={offlineEvaluationPath}>{zh ? "离线验证" : "Offline validation"}</NavLink>
    <NavLink end to={formalEvaluationPath}>{zh ? "正式评测" : "Formal evaluation"}</NavLink>
  </nav>;
}
