import "./style.css";
import { createThread, getMe, getThread, listThreads, sendMessage } from "./api";
import type { Message, Thread, ToolResult, User } from "./events";

// Routes (location.hash): "" = new conversation, "#<thread id>" = thread, "#profile" = profile page.

const NEW_TITLE = "New conversation";
const $ = <T extends HTMLElement>(sel: string) => document.querySelector<T>(sel)!;
const threadList = $<HTMLUListElement>("#threads");
const title = $<HTMLHeadingElement>("#title");
const chat = $<HTMLElement>("#chat");
const profile = $<HTMLElement>("#profile");
const profileButton = $<HTMLButtonElement>("#profile-button");
const profileMenu = $<HTMLDivElement>("#profile-menu");
const log = $<HTMLDivElement>("#log");
const form = $<HTMLFormElement>("#composer");
const input = $<HTMLTextAreaElement>("#input");

let currentId: string | null = null;
let threads: Thread[] = [];
let me: User | null = null;
let cards = new Map<string, HTMLElement>();
let generation = 0; // bumped on every navigation; a stream from an older one stops drawing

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

function renderThreadList(): void {
  threadList.replaceChildren(
    ...threads.map((t) => {
      const li = el("li", t.id === currentId ? "active" : "", t.title ?? NEW_TITLE);
      li.onclick = () => (location.hash = t.id);
      return li;
    }),
  );
}

async function refreshThreads(): Promise<void> {
  threads = await listThreads();
  renderThreadList();
  if (currentId) title.textContent = threads.find((t) => t.id === currentId)?.title ?? NEW_TITLE;
}

function renderProfile(): void {
  if (!me) return;
  const card = el("div", "profile-card");
  const facts = el("dl");
  for (const [term, value] of [
    ["User ID", me.id],
    ["Authentication", me.auth === "dev" ? "Development profile, no login" : me.auth],
    ["Conversations", String(threads.length)],
  ]) {
    facts.append(el("dt", "", term), el("dd", "", value));
  }
  card.append(el("div", "avatar large", me.name[0]), el("h2", "", me.name), facts);
  profile.replaceChildren(card);
}

async function show(): Promise<void> {
  generation++;
  const route = location.hash.slice(1);
  const onProfile = route === "profile";
  chat.hidden = onProfile;
  profile.hidden = !onProfile;
  profileButton.classList.toggle("active", onProfile);
  currentId = onProfile ? null : route || null;

  if (onProfile) {
    title.textContent = "Profile";
    renderProfile();
  } else if (currentId) {
    const thread = await getThread(currentId);
    title.textContent = thread.title ?? NEW_TITLE;
    render(thread.messages);
  } else {
    title.textContent = NEW_TITLE;
    log.replaceChildren();
  }
  chat.classList.toggle("empty", !onProfile && !currentId);
  renderThreadList();
  if (!onProfile) input.focus();
}

async function submit(): Promise<void> {
  const text = input.value.trim();
  if (!text || form.inert) return;
  form.inert = true;
  input.value = "";
  const gen = generation;
  const drawing = () => gen === generation;
  let threadId = currentId;
  try {
    if (!threadId) {
      threadId = currentId = (await createThread()).id;
      history.replaceState(null, "", `#${threadId}`); // no hashchange: keep the current view
    }
    chat.classList.remove("empty");
    bubble("user", text);
    let reply: HTMLElement | null = null;
    let first = true;
    for await (const ev of sendMessage(threadId, text)) {
      if (first) {
        first = false;
        void refreshThreads(); // the server has set the title by now
      }
      if (!drawing()) continue; // navigated away; keep consuming so the run finishes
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
    if (drawing()) bubble("error", String(e));
  } finally {
    form.inert = false;
    await refreshThreads();
    // Came back to this thread mid-run: the live view is partial, so redraw from storage.
    if (!drawing() && currentId === threadId && threadId) render((await getThread(threadId)).messages);
    if (!chat.hidden) input.focus();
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
$<HTMLButtonElement>("#new").onclick = () => (location.hash = "");

// Profile menu (native popover, opened by the profile button's popovertarget).
$<HTMLButtonElement>("#open-profile").onclick = () => {
  profileMenu.hidePopover();
  location.hash = "profile";
};

type Theme = "system" | "light" | "dark";
const themeButtons = profileMenu.querySelectorAll<HTMLButtonElement>("[data-theme-option]");
function setTheme(theme: Theme): void {
  document.documentElement.dataset.theme = theme; // CSS maps this to color-scheme
  localStorage.setItem("theme", theme);
  themeButtons.forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.themeOption === theme)));
}
themeButtons.forEach((b) => (b.onclick = () => setTheme(b.dataset.themeOption as Theme)));
setTheme((document.documentElement.dataset.theme as Theme) ?? "system");
// An unknown thread id (deleted, mistyped) falls back to a new conversation.
window.onhashchange = () => show().catch(() => (location.hash = ""));

async function start(): Promise<void> {
  [me, threads] = await Promise.all([getMe(), listThreads()]);
  profileButton.querySelector(".avatar")!.textContent = me.name[0];
  profileButton.querySelector(".name")!.textContent = me.name;
  await show().catch(() => (location.hash = ""));
}
void start();
