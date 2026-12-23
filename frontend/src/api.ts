import type { AgentEvent, Message, Settings, Thread, User } from "./events";

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(path, init);
  if (!res.ok) throw new Error(`${res.status}: ${await res.text()}`);
  return res.json() as Promise<T>;
}

export const getMe = () => request<User>("/api/me");
export const listThreads = () => request<Thread[]>("/api/threads");
export const createThread = () => request<Thread>("/api/threads", { method: "POST" });
export const getThread = (id: string) => request<Thread & { messages: Message[] }>(`/api/threads/${id}`);
export const listModels = () => request<string[]>("/api/models");
export const getSettings = () => request<Settings>("/api/settings");
export const saveSettings = (s: Settings) =>
  request<Settings>("/api/settings", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(s),
  });

/** POST a message and yield the agent's SSE events as they arrive. */
/** Aborting `signal` disconnects, which cancels the run on the server. */
export async function* sendMessage(threadId: string, content: string, signal: AbortSignal): AsyncGenerator<AgentEvent> {
  const res = await fetch(`/api/threads/${threadId}/messages`, {
    method: "POST",
    signal,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ content }),
  });
  if (!res.ok || !res.body) throw new Error(`${res.status}: ${await res.text()}`);

  const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) return;
    buffer += value;
    let end: number;
    while ((end = buffer.indexOf("\n\n")) >= 0) {
      const frame = buffer.slice(0, end);
      buffer = buffer.slice(end + 2);
      let event = "";
      let data = "";
      for (const line of frame.split("\n")) {
        if (line.startsWith("event: ")) event = line.slice(7);
        else if (line.startsWith("data: ")) data += line.slice(6);
      }
      if (event) yield { event, data: JSON.parse(data) } as AgentEvent;
    }
  }
}
