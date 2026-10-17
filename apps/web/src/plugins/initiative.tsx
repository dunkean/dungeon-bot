import { InitiativePanel } from "../Initiative";
import type { UIPlugin } from "../Plugins";
export default {
  id: "initiative",
  area: "combat",
  panels: {
    lobby: ({ session, personId }) => (
      <InitiativePanel session={session} personId={personId} />
    ),
  },
} satisfies UIPlugin;
