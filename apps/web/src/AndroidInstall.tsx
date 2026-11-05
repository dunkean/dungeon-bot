import { useEffect, useState, type CSSProperties } from "react";
import { createPortal } from "react-dom";
import { androidBridge } from "./audio";

const JOIN_PATHS = ["/t", "/a", "/j", "/join"];

const panelStyle: CSSProperties = {
  padding: "16px",
  background: "#2a2622",
  borderBottom: "2px solid #d9a441",
  color: "#f2e6d0",
};
const installStyle: CSSProperties = {
  display: "block",
  margin: "12px 0 8px",
  padding: "14px",
  borderRadius: "8px",
  background: "#d9a441",
  color: "#14151b",
  fontWeight: 700,
  textAlign: "center",
  textDecoration: "none",
};

function outsideTheApp() {
  const agent = navigator.userAgent;
  return (
    /Android/i.test(agent) && !/DungeonBotApp\//.test(agent) && !androidBridge()
  );
}

/** Starts inside the tap: the browser refuses clipboard access afterwards. */
async function copy(text: string) {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    return false;
  }
}

/** The join page mounts this at its end, but installing has to come before anything else there. */
function useTopOfPage(active: boolean) {
  const [host, setHost] = useState<HTMLElement | null>(null);
  useEffect(() => {
    if (!active) return;
    const element = document.createElement("div");
    document.body.prepend(element);
    setHost(element);
    return () => {
      element.remove();
      setHost(null);
    };
  }, [active]);
  return host;
}

/**
 * On an Android browser. Browser cookies are not shared with the app's WebView, so whoever joins here
 * would have to join again in the app. The tap on the install button leaves the link in the clipboard,
 * where the app finds it at its first launch: without the Play Store nothing else carries it over.
 */
export function AndroidInstall({ link }: { link: string }) {
  const [copied, setCopied] = useState<boolean | null>(null);
  const shown = outsideTheApp();
  const onJoinPage = JOIN_PATHS.includes(location.pathname);
  const top = useTopOfPage(shown && onJoinPage);
  if (!shown) return null;
  const panel = (
    <div className="android-install" style={panelStyle}>
      <strong>Installez d’abord l’application</strong>
      <p style={{ margin: "6px 0 0" }}>
        Sur Android, tout se passe dans l’app : elle garde le micro ouvert écran
        éteint. Ne continuez pas ici.
      </p>
      <a
        href="/app/dungeonbot.apk"
        download
        style={installStyle}
        onClick={() => void copy(link).then(setCopied)}
      >
        Installer l’app
      </a>
      <p style={{ margin: "0 0 8px", fontSize: "0.9em" }}>
        Si Android parle de « source inconnue », autorisez l’installation, puis
        ouvrez l’app.
      </p>
      {copied === false && (
        <p role="status" style={{ margin: "0 0 8px", wordBreak: "break-all" }}>
          Copie impossible. Collez ce lien dans l’app : {link}
        </p>
      )}
      <a
        href={`dungeonbot://open?url=${encodeURIComponent(link)}`}
        style={{ color: "#d9a441" }}
      >
        Ouvrir dans l’app
      </a>
    </div>
  );
  if (!onJoinPage) return panel;
  return top ? createPortal(panel, top) : null;
}
