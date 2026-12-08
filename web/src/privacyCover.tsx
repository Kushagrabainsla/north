// The privacy cover: north's logo over the whole window, so nothing on the dashboard shows or moves
// while you work, share your screen or step away. North keeps working; only this browser window changes.
// It stays on after a reload, and it is this browser's own choice (Apple: cover with one quick action,
// and make clear that it is on).

import { useEffect } from "react";
import { UI_PREFERENCE_KEYS, usePersistentState } from "./hooks";

/** Asks the Layout to put the cover on, from anywhere: the ⌘K palette, a button. */
export const COVER_EVENT = "north:cover";

/** ⌘⇧. on a Mac, Ctrl+Shift+. elsewhere: puts the cover on, and takes it off again. Works while typing.
 *  The full stop key by its code, or by its name: with Shift held, layouts name it "." or ">". */
export const isCoverShortcut = (event: Pick<KeyboardEvent, "code" | "key" | "shiftKey" | "metaKey" | "ctrlKey">) =>
  (event.code === "Period" || event.key === "." || event.key === ">") && event.shiftKey && (event.metaKey || event.ctrlKey);

export const coverShortcutLabel = (platform: string) => (/mac/i.test(platform) ? "⌘⇧." : "Ctrl+Shift+.");

const thisPlatform = () => (typeof navigator === "undefined" ? "" : navigator.platform || "");

/** Whether the cover is on, and the switch. The shortcut and the cover event both work while it is on or off. */
export function usePrivacyCover() {
  const [covered, setCovered] = usePersistentState(UI_PREFERENCE_KEYS.privacyCover, false, value => typeof value === "boolean");
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (!isCoverShortcut(event)) return;
      event.preventDefault();
      setCovered(value => !value);
    };
    const onCover = () => setCovered(true);
    window.addEventListener("keydown", onKey);
    window.addEventListener(COVER_EVENT, onCover);
    return () => {
      window.removeEventListener("keydown", onKey);
      window.removeEventListener(COVER_EVENT, onCover);
    };
  }, [setCovered]);
  return { covered, cover: () => setCovered(true), uncover: () => setCovered(false) };
}

/** Only the logo. A click, or the shortcut, shows north again; the line under the logo shows on hover. */
export function PrivacyCover({ onShow }: { onShow: () => void }) {
  return <button type="button" className="privacy-cover" onClick={onShow} aria-label="Show north">
    <span className="welcome-wordmark">north<span aria-hidden="true">.</span></span>
    <small>Click or press {coverShortcutLabel(thisPlatform())} to show north</small>
  </button>;
}
