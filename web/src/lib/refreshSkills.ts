import { listProposals, listSkills } from "../api/skills";
import { useSessionStore } from "../stores/sessionStore";

/** Count the library and what Agents proposed again: when the sidebar loads,
 * after a change on the Skills page, and when an Agent writes or proposes a
 * skill in a conversation (its card says so). */
export async function refreshSkills(): Promise<void> {
  const { token, setSkillCounts } = useSessionStore.getState();
  if (!token) return;
  try {
    const [skills, proposals] = await Promise.all([listSkills(token), listProposals(token)]);
    setSkillCounts({ count: skills.length, proposed: proposals.length });
  } catch {
    // The counts stay as they were; the next change or visit reads them again.
  }
}
