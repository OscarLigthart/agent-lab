// Mirrors the backend by hand (core: agent_lab/agent.py; server: agent_lab_server/db.py). Change both sides together.

export interface Thread {
  id: string;
  title: string | null;
  created_at: string;
  updated_at: string;
}

export interface User {
  id: string;
  name: string;
  auth: "dev"; // M8 adds real login modes
}

export interface Settings {
  model: string; // provider/model, e.g. "local/qwen3:8b"
  max_turns: number;
  max_tool_calls: number;
  thinking: "off" | "low" | "medium" | "high"; // how hard the model thinks; Claude can't go below low
  readonly sandbox?: "firecracker" | "local"; // set by the server at startup; ignored on save
}

export interface ToolCall {
  id: string;
  type: "function";
  function: { name: string; arguments: string };
}

/** created_at and reasoning are added for the UI by GET /api/threads/{id}; models never see them. */
export type Message = { created_at?: string } & (
  | { role: "user"; content: string }
  | { role: "assistant"; content: string | null; tool_calls?: ToolCall[]; reasoning?: string }
  | { role: "tool"; tool_call_id: string; content: string } // content: JSON ToolResult
);

export interface ToolResult {
  stdout?: string;
  stderr?: string;
  exit_code?: number;
  duration_ms?: number;
  truncated?: boolean;
  timed_out?: boolean;
  error?: string;
}

export type AgentEvent =
  | { event: "message.delta"; data: { text: string } }
  | { event: "reasoning.delta"; data: { text: string } }
  | { event: "tool.started"; data: { call_id: string; code: string } }
  | { event: "tool.completed"; data: { call_id: string } & ToolResult }
  | { event: "message.completed"; data: Record<string, never> }
  | { event: "error"; data: { message: string } };
