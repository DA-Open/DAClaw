import { UserRound } from "lucide-react";
import "./harness-account.css";

export function HarnessAccountAvatar({ avatar }: { avatar?: string | null }) {
  return <span className="dara-harness-avatar" aria-hidden="true">
    {avatar ? <img src={avatar} alt="" /> : <UserRound />}
  </span>;
}
