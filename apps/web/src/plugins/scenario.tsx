import { ScenarioPanel } from "../Scenario";
import type { UIPlugin } from "../Plugins";
export default {
  id: "scenario",
  area: "story",
  panels: {
    lobby: ({ session }) =>
      session.can_manage ? <ScenarioPanel session={session} /> : null,
  },
} satisfies UIPlugin;
