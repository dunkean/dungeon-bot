import { useQueryClient } from "@tanstack/react-query";
import { KnowledgePanel, KnowledgeSettings } from "../Knowledge";
import type { UIPlugin, PluginContext } from "../Plugins";
function Settings({ session }: PluginContext) {
  const client = useQueryClient();
  return (
    <KnowledgeSettings
      session={session}
      refresh={() => client.invalidateQueries()}
    />
  );
}
export default {
  id: "knowledge",
  area: "settings",
  panels: {
    lobby: Settings,
    timeline: ({ session }) => <KnowledgePanel session={session} />,
  },
} satisfies UIPlugin;
