import { authHeaders } from "../auth/session";

const apiBase = import.meta.env.VITE_API_BASE_URL ?? "";

export type MemoryKind = "user" | "memory";

export interface MemoryNote {
  id: string;
  kind: MemoryKind;
  content: string;
  status: "active" | "pending";
  source: string;
  updated_at: string;
}

export interface MemoryList {
  kind: MemoryKind;
  label: string;
  limit: number;
  used: number;
  percent: number;
  notes: MemoryNote[];
}

export interface MemoryOverview {
  lists: MemoryList[];
  pending: MemoryNote[];
  settings: {
    auto_learn: boolean;
    write_approval: boolean;
    review_interval: number;
    messages_until_review: number;
  };
  last_review: { at: string | null; status: string | null; detail: string | null };
}

export interface HistoryResult {
  message_id: string;
  conversation_id: string;
  document_id: string | null;
  space: string | null;
  title: string;
  role: string;
  snippet: string;
  created_at: string;
}

async function failure(response: Response, fallback: string): Promise<Error> {
  const body = (await response.json().catch(() => null)) as { detail?: string } | null;
  return new Error(typeof body?.detail === "string" ? body.detail : fallback);
}

async function send<T>(path: string, method: string, body: unknown, fallback: string): Promise<T> {
  const response = await fetch(`${apiBase}/api/v1/memory${path}`, {
    method,
    headers: { "Content-Type": "application/json", ...authHeaders() },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!response.ok) {
    throw await failure(response, fallback);
  }
  return response.status === 204 ? (undefined as T) : ((await response.json()) as T);
}

export function loadMemory(): Promise<MemoryOverview> {
  return send("", "GET", undefined, "Your memory could not be loaded");
}

export function addMemoryNote(kind: MemoryKind, content: string): Promise<MemoryNote> {
  return send("/notes", "POST", { kind, content }, "That note could not be saved");
}

export function changeMemoryNote(id: string, content: string): Promise<MemoryNote> {
  return send(`/notes/${id}`, "PATCH", { content }, "That note could not be changed");
}

export function deleteMemoryNote(id: string): Promise<void> {
  return send(`/notes/${id}`, "DELETE", undefined, "That note could not be removed");
}

export function approveMemoryNote(id: string): Promise<MemoryNote> {
  return send(`/notes/${id}/approve`, "POST", undefined, "That note could not be approved");
}

export function changeMemorySettings(changes: {
  auto_learn?: boolean;
  write_approval?: boolean;
}): Promise<MemoryOverview["settings"]> {
  return send("/settings", "PUT", changes, "The setting could not be saved");
}

export function reviewMemoryNow(): Promise<{
  ran: boolean;
  review: MemoryOverview["last_review"];
}> {
  return send("/review", "POST", undefined, "The review could not run");
}

export async function searchHistory(query: string): Promise<HistoryResult[]> {
  const response = await fetch(`${apiBase}/api/v1/memory/history?q=${encodeURIComponent(query)}`, {
    headers: authHeaders(),
  });
  if (!response.ok) {
    throw await failure(response, "The search failed");
  }
  return (await response.json()) as HistoryResult[];
}
