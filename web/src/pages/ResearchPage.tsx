import { Navigate, NavLink, Route, Routes } from "react-router-dom";
import { Play, Trophy, Wand2 } from "lucide-react";
import { useI18n } from "@/i18n";
import LeaderboardPage from "./LeaderboardPage";
import ResearchEvaluationPage from "./ResearchEvaluationPage";
import ResearchFormalEvaluationPage from "./ResearchFormalEvaluationPage";
import ResearchWorkbenchPage, { ResearchLegacyScores } from "./ResearchWorkbenchPage";
import { formalEvaluationPath, offlineEvaluationPath } from "./ResearchEvaluationModes";
import SynthesisPage from "./SynthesisPage";
import type { HarnessClient } from "../workspace/harnessClient";
import "./research.css";

const subsections = [
  { path: "/research/leaderboard", en: "Benchmark", zh: "评测", icon: Trophy },
  { path: "/research/synthesis", en: "Data Synthesis", zh: "数据合成", icon: Wand2 },
  { path: offlineEvaluationPath, en: "Evaluation Runs", zh: "评测执行", icon: Play },
] as const;

export function ResearchNav({ onNavigate, workbench }: { onNavigate?: () => void; workbench?: boolean }) {
  const { locale } = useI18n();
  const links = workbench ? [
    { path: offlineEvaluationPath, en: "Evaluations", zh: "评测", icon: Trophy },
    subsections[1],
  ] : subsections;
  return <nav className="dara-research-nav" aria-label={locale === "zh" ? "科研子页面" : "Research pages"}>
    {links.map(({ path, en, zh, icon: Icon }) => <NavLink key={path} to={path} onClick={onNavigate}>
      <Icon size={15} aria-hidden="true" />{locale === "zh" ? zh : en}
    </NavLink>)}
  </nav>;
}

export default function ResearchPage({ account, client }: { account: string; client?: HarnessClient }) {
  const scores = client && <ResearchWorkbenchPage key={account} client={client} account={account} />;
  return <div className="dara-research-content">
    <Routes>
      <Route path="/research/leaderboard" element={client ? <ResearchLegacyScores key={account} client={client} /> : <LeaderboardPage />} />
      <Route path="/research/synthesis" element={<SynthesisPage account={account} client={client} />} />
      <Route path={offlineEvaluationPath} element={scores || <ResearchEvaluationPage key={account} />} />
      <Route path={formalEvaluationPath} element={scores || <ResearchFormalEvaluationPage key={account} account={account} />} />
      <Route path="*" element={<Navigate to={client ? offlineEvaluationPath : "/research/leaderboard"} replace />} />
    </Routes>
  </div>;
}
