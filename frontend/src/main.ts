import "./style.css";
import { createThread, getThread, listThreads, sendMessage } from "./api";
import type { Message, ToolResult } from "./events";

const $ = <T extends HTMLElement>(sel: string) => document.querySelector<T>(sel)!;
const threadList = $<HTMLUListElement>("#threads");
const log = $<HTMLDivElement>("#log");
const form = $<HTMLFormElement>("#composer");
const input = $<HTMLTextAreaElement>("#input");

let currentId: string | null = location.hash.slice(1) || null;
let cards = new Map<string, HTMLElement>();

function el<K extends keyof HTMLElementTagNameMap>(tag: K, cls = "", text = ""): HTMLElementTagNameMap[K] {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text) node.textContent = text;
  return node;
}

function append(node: HTMLElement): HTMLElement {
  log.append(node);
  log.scrollTop = log.scrollHeight;
  return node;
}

const bubble = (role: "user" | "assistant" | "error", text = "") => append(el("div", `msg ${role}`, text));

function toolCard(callId: string, code: string): void {
  const card = el("details", "tool");
  card.open = true;
  const summary = el("summary");
  summary.append(el("span", "", "execute_code"), el("span", "badge running", "running"));
  card.append(summary, el("pre", "code", code), el("div", "output"));
  cards.set(callId, append(card));
}

function completeTool(callId: string, r: ToolResult): void {
  const card = cards.get(callId);
  if (!card) return;
  const badge = card.querySelector(".badge")!;
  const ok = r.exit_code === 0;
  badge.className = `badge ${ok ? "ok" : "fail"}`;
  badge.textContent = r.error ? "error" : r.timed_out ? "timed out" : `exit ${r.exit_code}`;
  if (r.duration_ms !== undefined) badge.textContent += ` · ${r.duration_ms} ms`;

  const out = card.querySelector(".output")!;
  for (const [label, text] of [["stdout", r.stdout], ["stderr", r.stderr], ["error", r.error]] as const) {
    if (!text) continue;
    out.append(el("div", "label", label), el("pre", label, text));
  }
  if (r.truncated) out.append(el("div", "label", "output truncated"));
  log.scrollTop = log.scrollHeight;
}

function render(messages: Message[]): void {
  log.replaceChildren();
  cards = new Map();
  for (const m of messages) {
    if (m.role === "user") bubble("user", m.content);
    else if (m.role === "assistant") {
      if (m.content) bubble("assistant", m.content);
      for (const call of m.tool_calls ?? []) {
        let code = call.function.arguments;
        try {
          code = JSON.parse(code).code ?? code;
        } catch {}
        toolCard(call.id, code);
      }
    } else completeTool(m.tool_call_id, JSON.parse(m.content));
  }
  // A stored call with no result was cut off mid-run; the agent sees it as interrupted too.
  for (const [id, card] of cards) {
    if (card.querySelector(".badge.running")) completeTool(id, { error: "interrupted" });
  }
}

async function refreshThreads(): Promise<void> {
  const threads = await listThreads();
  threadList.replaceChildren(
    ...threads.map((t) => {
      const li = el("li", t.id === currentId ? "active" : "", t.title ?? "New conversation");
      li.onclick = () => open(t.id);
      return li;
    }),
  );
}

async function open(id: string | null): Promise<void> {
  currentId = id;
  history.replaceState(null, "", id ? `#${id}` : location.pathname);
  if (id) render((await getThread(id)).messages);
  else log.replaceChildren();
  await refreshThreads();
  input.focus();
}

async function submit(): Promise<void> {
  const text = input.value.trim();
  if (!text || form.inert) return;
  form.inert = true;
  input.value = "";
  try {
    if (!currentId) currentId = (await createThread()).id;
    history.replaceState(null, "", `#${currentId}`);
    bubble("user", text);
    let reply: HTMLElement | null = null;
    for await (const ev of sendMessage(currentId, text)) {
      switch (ev.event) {
        case "message.delta":
          reply ??= bubble("assistant");
          reply.textContent += ev.data.text;
          log.scrollTop = log.scrollHeight;
          break;
        case "tool.started":
          reply = null;
          toolCard(ev.data.call_id, ev.data.code);
          break;
        case "tool.completed":
          completeTool(ev.data.call_id, ev.data);
          break;
        case "error":
          bubble("error", ev.data.message);
          break;
      }
    }
  } catch (e) {
    bubble("error", String(e));
  } finally {
    form.inert = false;
    input.focus();
    await refreshThreads();
  }
}

form.onsubmit = (e) => {
  e.preventDefault();
  void submit();
};
input.onkeydown = (e) => {
  if (e.key === "Enter" && !e.shiftKey) {
    e.preventDefault();
    void submit();
  }
};
$<HTMLButtonElement>("#new").onclick = () => open(null);

open(currentId).catch(() => open(null));
