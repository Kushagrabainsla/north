import { post } from "./api";
import type { Conversation } from "./types";

/** The draft a session's composer opens with. The chat page reads it from here. */
export const draftKey = (conversationId: string) => `north-chat-draft:${conversationId}`;

/** "Ask North to change this": a new session whose composer holds the request, ready for you to
 *  read, change and send. Nothing is sent for you. Returns the session's page. */
export async function askNorth(title: string, request: string): Promise<string> {
  const session = await post<Conversation>("/web/api/conversations", { title });
  try {
    localStorage.setItem(draftKey(session.id), request);
  } catch {
    // Private mode: the session opens with an empty composer, which still works.
  }
  return `/sessions/${session.id}`;
}
