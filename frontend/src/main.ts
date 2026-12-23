import "./style.css";
import { createThread, getMe, getSettings, getThread, listModels, listThreads, saveSettings, sendMessage } from "./api";
import type { Message, Settings, Thread, ToolResult, User } from "./events";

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
const sendButton = $<HTMLButtonElement>("#send");

let currentId: string | null = null;
let threads: Thread[] = [];
let me: User | null = null;
let cards = new Map<string, HTMLElement>();
let generation = 0; // bumped on every navigation; a stream from an older one stops drawing
let run: AbortController | null = null; // set while a run is in flight; abort() is the stop button
let thinking: HTMLElement | null = null;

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

const bubble = (role: "user" | "assistant" | "error" | "note", text = "") => append(el("div", `msg ${role}`, text));

/** Animated dots at the end of the log while waiting on the model. */
function setThinking(on: boolean): void {
  if (on && !thinking?.isConnected) {
    thinking = el("div", "thinking");
    thinking.setAttribute("role", "status");
    thinking.append(el("span", "dot"), el("span", "dot"), el("span", "dot"), el("span", "", "Thinking"));
    append(thinking);
  } else if (!on) {
    thinking?.remove();
    thinking = null;
  }
}

/** The round button: play (send) when idle, red stop while a run is in flight. */
function updateSend(): void {
  sendButton.classList.toggle("stop", run !== null);
  sendButton.ariaLabel = sendButton.title = run ? "Stop" : "Send";
  sendButton.disabled = !run && !input.value.trim();
}

function growInput(): void {
  input.style.height = "auto";
  input.style.height = `${input.scrollHeight}px`; // CSS max-height caps it, then it scrolls
}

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
  if (!text || run) return;
  const controller = (run = new AbortController());
  input.value = "";
  growInput();
  updateSend();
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
    setThinking(true);
    let reply: HTMLElement | null = null;
    let first = true;
    for await (const ev of sendMessage(threadId, text, controller.signal)) {
      if (first) {
        first = false;
        void refreshThreads(); // the server has set the title by now
      }
      if (!drawing()) continue; // navigated away; keep consuming so the run finishes
      switch (ev.event) {
        case "message.delta":
          setThinking(false);
          reply ??= bubble("assistant");
          reply.textContent += ev.data.text;
          log.scrollTop = log.scrollHeight;
          break;
        case "tool.started":
          setThinking(false);
          reply = null;
          toolCard(ev.data.call_id, ev.data.code);
          break;
        case "tool.completed":
          completeTool(ev.data.call_id, ev.data);
          setThinking(true); // the model reads the result next
          break;
        case "message.completed":
          setThinking(false);
          break;
        case "error":
          setThinking(false);
          bubble("error", ev.data.message);
          break;
      }
    }
  } catch (e) {
    if (drawing()) {
      setThinking(false);
      if (!controller.signal.aborted) bubble("error", String(e));
      else {
        for (const [id, card] of cards) if (card.querySelector(".badge.running")) completeTool(id, { error: "stopped" });
        bubble("note", "Stopped");
      }
    }
  } finally {
    run = null;
    updateSend();
    if (drawing()) setThinking(false);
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
input.oninput = () => {
  growInput();
  updateSend();
};
// While a run is in flight the button is a stop button, not a submit.
sendButton.onclick = (e) => {
  if (!run) return;
  e.preventDefault();
  run.abort();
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
// Settings menu: a popover above the composer, opened by its settings button or model chip.
// Each change is saved on the server at once and applies from the next message.
const settingsMenu = $<HTMLDivElement>("#settings-menu");
const settingsForm = $<HTMLFormElement>("#settings-form");
const settingsError = $<HTMLParagraphElement>(".settings-error");
const field = (name: string) => settingsForm.elements.namedItem(name) as HTMLInputElement | HTMLSelectElement;
const split = (id: string) => [id.slice(0, id.indexOf("/")), id.slice(id.indexOf("/") + 1)];
let settings: Settings | null = null;

function showSettings(s: Settings): void {
  settings = s;
  const chip = $<HTMLButtonElement>("#model-chip");
  chip.textContent = split(s.model)[1];
  chip.title = `Model: ${s.model}`;
  field("max_turns").value = String(s.max_turns);
  field("max_tool_calls").value = String(s.max_tool_calls);
}

async function fillModels(): Promise<void> {
  const models = await listModels();
  if (!settings) return;
  const current = settings.model;
  const groups = new Map<string, HTMLOptGroupElement>(); // one per provider
  // The saved model stays selectable even if discovery missed it (server down, `ant auth login`).
  for (const id of models.includes(current) ? models : [current, ...models]) {
    const [provider, name] = split(id);
    if (!groups.has(provider)) groups.set(provider, Object.assign(el("optgroup"), { label: provider }));
    groups.get(provider)!.append(new Option(name, id));
  }
  const select = field("model");
  select.replaceChildren(...groups.values());
  select.value = current;
}

settingsMenu.addEventListener("beforetoggle", (e) => {
  if ((e as ToggleEvent).newState !== "open") return;
  // Pin it above the composer's right edge; the popover itself sits in the top layer.
  const box = $(".box").getBoundingClientRect();
  settingsMenu.style.right = `${innerWidth - box.right}px`;
  settingsMenu.style.bottom = `${innerHeight - box.top + 8}px`;
  settingsError.hidden = true;
  if (settings && !field("model").value) field("model").replaceChildren(new Option(split(settings.model)[1], settings.model));
  fillModels().catch((err) => showSettingsError(err)); // fresh, so newly pulled local models appear
});

function showSettingsError(err: unknown): void {
  settingsError.textContent = String(err);
  settingsError.hidden = false;
}

settingsForm.onsubmit = (e) => e.preventDefault();
settingsForm.onchange = async () => {
  if (!settingsForm.reportValidity()) return;
  try {
    showSettings(await saveSettings({
      model: field("model").value,
      max_turns: Number(field("max_turns").value),
      max_tool_calls: Number(field("max_tool_calls").value),
    }));
    settingsError.hidden = true;
  } catch (err) {
    showSettingsError(err);
    if (settings) {
      field("model").value = settings.model; // back to what's actually saved
      showSettings(settings);
    }
  }
};

// An unknown thread id (deleted, mistyped) falls back to a new conversation.
window.onhashchange = () => show().catch(() => (location.hash = ""));

async function start(): Promise<void> {
  const [user, list, saved] = await Promise.all([getMe(), listThreads(), getSettings()]);
  [me, threads] = [user, list];
  showSettings(saved);
  profileButton.querySelector(".avatar")!.textContent = me.name[0];
  profileButton.querySelector(".name")!.textContent = me.name;
  await show().catch(() => (location.hash = ""));
}
void start();
