import { CopilotPanel } from "../Copilot";
import type { UIPlugin } from "../Plugins";

export default {
  id: "gm-assistant",
  area: "assistant",
  panels: {
    lobby: ({ session, personId }) => (
      <CopilotPanel session={session} personId={personId} />
    ),
  },
} satisfies UIPlugin;
