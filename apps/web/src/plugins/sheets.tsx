import { SheetsPanel } from "../Sheets";
import type { UIPlugin } from "../Plugins";
export default {
  id: "character-sheets",
  area: "characters",
  panels: {
    lobby: ({ session, personId }) => (
      <SheetsPanel session={session} personId={personId} />
    ),
  },
} satisfies UIPlugin;
