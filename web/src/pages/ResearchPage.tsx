import { Navigate, NavLink, Route, Routes } from "react-router-dom";
import { Play, Trophy, Wand2 } from "lucide-react";
import { useI18n } from "@/i18n";
import LeaderboardPage from "./LeaderboardPage";
import ResearchEvaluationPage from "./ResearchEvaluationPage";
import ResearchFormalEvaluationPage from "./ResearchFormalEvaluationPage";
import { formalEvaluationPath, offlineEvaluationPath } from "./ResearchEvaluationModes";
import SynthesisPage from "./SynthesisPage";
import type { HarnessClient } from "../workspace/harnessClient";
import "./research.css";

const subsections = [
  { path: "/research/leaderboard", en: "Benchmark", zh: "评测", icon: Trophy },
  { path: "/research/synthesis", en: "Data Synthesis", zh: "数据合成", icon: Wand2 },
  { path: offlineEvaluationPath, en: "Evaluation Runs", zh: "评测执行", icon: Play },
] as const;

export function ResearchNav({ onNavigate }: { onNavigate?: () => void }) {
  const { locale } = useI18n();
  return <nav className="dara-research-nav" aria-label={locale === "zh" ? "科研子页面" : "Research pages"}>
    {subsections.map(({ path, en, zh, icon: Icon }) => <NavLink key={path} to={path} onClick={onNavigate}>
      <Icon size={15} aria-hidden="true" />{locale === "zh" ? zh : en}
    </NavLink>)}
  </nav>;
}

export default function ResearchPage({ account, client }: { account: string; client?: HarnessClient }) {
  return <div className="dara-research-content">
    <Routes>
      <Route path="/research/leaderboard" element={<LeaderboardPage client={client} />} />
      <Route path="/research/synthesis" element={<SynthesisPage account={account} client={client} />} />
      <Route path={offlineEvaluationPath} element={<ResearchEvaluationPage key={account} client={client} />} />
      <Route path={formalEvaluationPath} element={<ResearchFormalEvaluationPage key={account} account={account} client={client} />} />
      <Route path="*" element={<Navigate to="/research/leaderboard" replace />} />
    </Routes>
  </div>;
}
