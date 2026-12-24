import "./style.css";
import DOMPurify from "dompurify";
import { marked } from "marked";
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
let thought: HTMLElement | null = null; // the thought streaming right now
// While render() replays stored messages: the previous message's and this message's times, so a
// reloaded trace shows when it started and how long it took. Live, it's null and the clock is used.
let clock: { prev: number; now: number } | null = null;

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

function bubble(role: "user" | "assistant" | "error" | "note", text = ""): HTMLElement {
  finishTraces(); // a message ends the steps before it
  if (role !== "assistant") return append(el("div", `msg ${role}`, text));
  const node = append(el("div", "msg assistant"));
  markdown(node, text);
  return node;
}

/** The answer as Markdown. The model's text is untrusted (it can echo tool output or a web page),
 *  so the HTML is sanitised before it touches the page, and links open in a new tab. Images are
 *  dropped: loading one would send whatever its URL carries (say, the chat) to any server.
 *  ponytail: re-renders the whole answer on every delta; fine for chat-sized answers. */
function markdown(node: HTMLElement, text: string): void {
  node.dataset.md = text;
  node.innerHTML = DOMPurify.sanitize(marked.parse(text, { async: false }), { FORBID_TAGS: ["img"] });
  for (const a of node.querySelectorAll("a")) Object.assign(a, { target: "_blank", rel: "noopener noreferrer" });
}

/** The agent's working steps (thoughts, tool calls, waiting dots) go on a quieter timeline, an icon
 *  per step, from "Started today at 11:47:49" to "Took 28 s". It's open while they happen; when
 *  they're done it collapses into a one-line summary, "Took 28 s · 2 tools called", that opens it. */
type StepKind = "start" | "think" | "thought" | "tool" | "end";

function addStep(node: HTMLElement, kind: StepKind): HTMLElement {
  const last = log.lastElementChild;
  let trace = last?.matches(".trace.live") ? (last as HTMLDetailsElement) : null;
  if (!trace) {
    const start = clock?.prev ?? Date.now();
    trace = el("details", "trace live");
    trace.open = true;
    trace.dataset.start = String(start);
    const steps = el("div", "steps");
    steps.append(el("div", "scroll")); // thoughts and tool calls; scrolls once it's tall
    trace.append(el("summary"), steps);
    append(trace);
    stepRow(trace, el("span", "", started(start)), "start");
  }
  stepRow(trace, node, kind);
  log.scrollTop = log.scrollHeight;
  return node;
}

function stepRow(trace: HTMLElement, node: HTMLElement, kind: StepKind): void {
  const step = el("div", `step step-${kind}`);
  step.append(el("span", "icon"), node);
  const scroll = trace.querySelector<HTMLElement>(".scroll")!;
  if (kind === "start" || kind === "end") {
    // Once the trace is done, its first and last rows close it again (the summary is hidden while open).
    step.tabIndex = 0;
    step.onclick = () => !trace.classList.contains("live") && ((trace as HTMLDetailsElement).open = false);
    step.onkeydown = (e) => e.key === "Enter" && step.click();
    if (kind === "start") scroll.before(step);
    else scroll.after(step);
  } else scroll.append(step);
  scroll.scrollTop = scroll.scrollHeight; // follow the newest step
}

function started(ms: number): string {
  const days = Math.round((new Date().setHours(0, 0, 0, 0) - new Date(ms).setHours(0, 0, 0, 0)) / 864e5);
  const day = days === 0 ? "today" : days === 1 ? "yesterday" : `on ${new Date(ms).toLocaleDateString()}`;
  return `Started ${day} at ${new Date(ms).toLocaleTimeString()}`;
}

function finishTraces(): void {
  for (const trace of log.querySelectorAll<HTMLDetailsElement>(".trace.live")) {
    const thoughts = trace.querySelectorAll(".thought").length;
    const tools = trace.querySelectorAll(".tool").length;
    if (!thoughts && !tools) {
      trace.remove(); // only waiting dots were there
      continue;
    }
    const secs = Math.round(((clock?.now ?? Date.now()) - Number(trace.dataset.start)) / 1000);
    const took = `Took ${duration(secs)}`;
    stepRow(trace, el("span", "", took), "end");
    trace.querySelector("summary")!.textContent = tools ? `${took} · ${tools} ${tools === 1 ? "tool" : "tools"} called` : took;
    trace.classList.remove("live");
    trace.open = false;
  }
}

const duration = (secs: number) => (secs < 60 ? `${secs} s` : `${Math.floor(secs / 60)} min ${secs % 60} s`);

/** Animated dots on the line while waiting on the model. */
function setThinking(on: boolean): void {
  if (on && !thinking?.isConnected) {
    thinking = el("div", "thinking");
    thinking.setAttribute("role", "status");
    thinking.append(el("span", "dot"), el("span", "dot"), el("span", "dot"), el("span", "", "Thinking"));
    addStep(thinking, "think");
  } else if (!on && thinking) {
    thinking.closest(".step")!.remove(); // finishTraces() drops a trace that ends up with no steps
    thinking = null;
  }
}

/** A thought: the model's reasoning, under a "Thinking…" label that becomes "Thought for N s".
 *  Once finished it's clamped to three lines; click the text of a longer one to open or close it. */
function addThought(text: string, streaming: boolean): HTMLElement {
  const node = el("div", streaming ? "thought streaming" : "thought");
  node.dataset.start = String(Date.now());
  const body = el("div", "text", text);
  node.append(el("div", "label", streaming ? "Thinking…" : "Thought"), body);
  // Measured on hover, when it's visible: a thought in a closed trace has no size yet.
  body.onpointerenter = () => {
    if (!node.matches(".streaming, .open")) node.classList.toggle("long", body.scrollHeight > body.clientHeight + 1);
  };
  body.onclick = () => node.classList.contains("long") && node.classList.toggle("open");
  addStep(node, "thought");
  return node;
}

function streamThought(delta: string): void {
  setThinking(false);
  thought ??= addThought("", true);
  const text = thought.querySelector<HTMLElement>(".text")!;
  text.textContent += delta;
  text.scrollTop = text.scrollHeight; // keep the newest lines in view
  text.classList.toggle("full", text.scrollHeight > text.clientHeight + 1);
  const scroll = thought.closest<HTMLElement>(".scroll")!;
  scroll.scrollTop = scroll.scrollHeight; // while it streams, show the newest lines
  log.scrollTop = log.scrollHeight;
}

function endThought(): void {
  if (!thought) return;
  const secs = Math.round((Date.now() - Number(thought.dataset.start)) / 1000);
  thought.classList.remove("streaming");
  thought.querySelector(".label")!.textContent = secs >= 1 ? `Thought for ${secs} s` : "Thought";
  thought.querySelector(".text")!.scrollTop = 0; // streaming left it at the end; the preview starts at the top
  thought = null;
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

/** A collapsed step: spinner, "Running code", the code's first line and a live timer.
 *  Click to see the full code, and its output once it finishes. */
function toolCard(callId: string, code: string): void {
  const card = el("details", "tool running");
  card.dataset.start = String(Date.now());
  const summary = el("summary");
  const firstLine = code.split("\n").find((line) => line.trim())?.trim() ?? "";
  summary.append(el("span", "status"), el("span", "title", "Running code"), el("code", "preview", firstLine),
    el("span", "badge running", "0s"));
  const output = el("div", "output");
  output.append(el("div", "label", "Running… the output appears when it finishes."));
  card.append(summary, el("div", "label", "Code"), el("pre", "code", code), output);
  cards.set(callId, addStep(card, "tool"));
}

// Tick the timer on every running step.
setInterval(() => {
  for (const card of log.querySelectorAll<HTMLElement>(".tool.running")) {
    card.querySelector(".badge")!.textContent = `${Math.floor((Date.now() - Number(card.dataset.start)) / 1000)}s`;
  }
}, 1000);

function toolTitle(r: ToolResult): string {
  if (r.error === "stopped" || r.error === "interrupted") return r.error === "stopped" ? "Stopped" : "Interrupted";
  if (r.error) return "Code not run"; // a result with only `error` never ran (see DATA_MODEL.md)
  if (r.timed_out) return "Timed out";
  return r.exit_code === 0 ? "Ran code" : "Code failed";
}

function completeTool(callId: string, r: ToolResult): void {
  const card = cards.get(callId);
  if (!card) return;
  const ok = r.exit_code === 0 && !r.error && !r.timed_out;
  card.classList.remove("running");
  card.classList.add(ok ? "ok" : "fail");
  card.querySelector(".title")!.textContent = toolTitle(r);
  const badge = card.querySelector(".badge")!;
  badge.className = `badge ${ok ? "ok" : "fail"}`;
  const parts = [r.exit_code ? `exit ${r.exit_code}` : "", r.duration_ms === undefined ? "" : r.duration_ms < 1000 ? `${r.duration_ms} ms` : `${(r.duration_ms / 1000).toFixed(1)} s`];
  badge.textContent = parts.filter(Boolean).join(" · ");

  const out = card.querySelector(".output")!;
  out.replaceChildren();
  for (const [label, text] of [["stdout", r.stdout], ["stderr", r.stderr], ["error", r.error]] as const) {
    if (!text) continue;
    out.append(el("div", "label", label), el("pre", label, text));
  }
  if (!out.children.length) out.append(el("div", "label", "No output"));
  if (r.truncated) out.append(el("div", "label", "output truncated"));
  log.scrollTop = log.scrollHeight;
}

function render(messages: Message[]): void {
  log.replaceChildren();
  thought = null;
  cards = new Map();
  for (const m of messages) {
    if (m.role === "user") finishTraces(); // an interrupted run's trace ends at its last step, not here
    const now = m.created_at ? Date.parse(m.created_at) : Date.now();
    clock = { prev: clock?.now ?? now, now };
    if (m.role === "user") bubble("user", m.content);
    else if (m.role === "assistant") {
      if (m.reasoning) addThought(m.reasoning, false);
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
  finishTraces();
  clock = null;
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
        case "reasoning.delta":
          reply = null;
          streamThought(ev.data.text);
          break;
        case "message.delta":
          endThought();
          setThinking(false);
          reply ??= bubble("assistant");
          markdown(reply, reply.dataset.md + ev.data.text);
          log.scrollTop = log.scrollHeight;
          break;
        case "tool.started":
          endThought();
          setThinking(false);
          reply = null;
          toolCard(ev.data.call_id, ev.data.code);
          break;
        case "tool.completed":
          completeTool(ev.data.call_id, ev.data);
          setThinking(true); // the model reads the result next
          break;
        case "message.completed":
          endThought();
          setThinking(false);
          break;
        case "error":
          endThought();
          setThinking(false);
          bubble("error", ev.data.message);
          break;
      }
    }
  } catch (e) {
    if (drawing()) {
      endThought();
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
    if (drawing()) {
      endThought();
      setThinking(false);
      finishTraces();
    }
    thought = null;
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
  field("thinking").value = s.thinking;
  const note = $<HTMLParagraphElement>(".sandbox-note");
  const isolated = s.sandbox === "firecracker";
  note.textContent = isolated ? "Code runs in a Firecracker microVM." : "Code runs as a local process: not isolated.";
  note.classList.toggle("warn", !isolated);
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
      thinking: field("thinking").value as Settings["thinking"],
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
