import { PrivateMessages } from "../PrivateMessages";
import type { UIPlugin } from "../Plugins";
export default {
  id: "private-messages",
  area: "messages",
  panels: {
    lobby: ({ session, personId }) => (
      <PrivateMessages session={session} personId={personId} />
    ),
  },
} satisfies UIPlugin;
