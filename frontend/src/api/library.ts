import { authHeaders } from "../auth/session";

export interface ExcelSheetReport {
  name: string;
  state: string;
  empty: boolean;
  rows: number;
  columns: number;
  column_names: string[];
  chunks: number;
  error: string | null;
  missing_cells?: number;
  duplicate_rows?: number;
  long_text_columns?: string[];
  duplicate_keys?: string[];
}

export interface ExcelIngestion {
  discovered: number;
  processed: number;
  embedded: number;
  stored: number;
  failed_count: number;
  failed: { sheet: string; error: string }[];
  empty: string[];
  hidden: string[];
  searchable: string[];
  complete: boolean;
  sheets: ExcelSheetReport[];
  relationships?: string[];
  long_text?: string[];
  duplicate_keys?: string[];
}

export interface LibraryDocument {
  id: string;
  filename: string;
  space: string;
  media_type: string;
  extractor: string;
  embedding_kind: string;
  owner_id: string;
  owner_name: string;
  owner_email: string;
  shared: boolean;
  excerpt: string;
  created_at: string;
  ingestion?: ExcelIngestion | null;
}

export interface LibraryExcerpt {
  chunk_index: number;
  content: string;
}

export interface LibraryAnswer {
  conversation_id: string;
  document_id: string;
  filename: string;
  status: string;
  answer: string | null;
  error_message: string | null;
  excerpts: LibraryExcerpt[];
}

export interface DocumentAccess {
  user_id: string;
  display_name: string;
  email: string;
  owner: boolean;
  relation: string;
}

const apiBase = import.meta.env.VITE_API_BASE_URL ?? "";

async function errorMessage(response: Response, fallback: string): Promise<string> {
  const body = (await response.json().catch(() => null)) as { detail?: string } | null;
  return typeof body?.detail === "string" ? body.detail : fallback;
}

export interface ExcelKnowledge {
  workbook_id: string;
  filename: string;
  version_id: string;
  version_number: number;
  document_id: string;
  file_hash: string;
  status: string;
  changes: { unchanged?: boolean; changes?: string[] };
  manifest: {
    sheet_count?: number;
    row_count?: number;
    sheets?: {
      name: string;
      visibility: string;
      rows: number;
      columns: { name: string; position: number; dtype: string; missing: number; unique: number; primary_key: boolean }[];
      date_anomalies?: string[];
      numeric_anomalies?: string[];
      formulas?: { count: number; examples: string[] };
    }[];
  };
  relationships: {
    id: string;
    source_sheet: string;
    source_column: string;
    target_sheet: string;
    target_column: string;
    relationship_type: string;
    matched_count: number;
    unmatched_source: number;
    unmatched_target: number;
    confidence: number;
    validation_status: string;
    approved: boolean;
  }[];
  rules: {
    id: string;
    sheet: string;
    column_name: string;
    statement: string;
    source: string;
    confirmation_status: string;
  }[];
  executions: {
    id: string;
    question: string;
    validation_status: string;
    created_at: string;
  }[];
  updated_at: string;
}

export async function loadWorkbookKnowledge(documentId: string): Promise<ExcelKnowledge> {
  const response = await fetch(`${apiBase}/api/v1/library/${documentId}/knowledge`, {
    headers: authHeaders(),
  });
  if (!response.ok) {
    throw new Error(await errorMessage(response, "Workbook knowledge could not be loaded"));
  }
  return (await response.json()) as ExcelKnowledge;
}

export async function updateWorkbookRelationship(
  documentId: string,
  relationshipId: string,
  approved: boolean,
): Promise<ExcelKnowledge> {
  const response = await fetch(
    `${apiBase}/api/v1/library/${documentId}/knowledge/relationships/${relationshipId}`,
    {
      method: "PATCH",
      headers: { "Content-Type": "application/json", ...authHeaders() },
      body: JSON.stringify({ approved }),
    },
  );
  if (!response.ok) {
    throw new Error(await errorMessage(response, "That relationship could not be updated"));
  }
  return (await response.json()) as ExcelKnowledge;
}

export async function addWorkbookRule(
  documentId: string,
  sheet: string,
  columnName: string,
  statement: string,
): Promise<ExcelKnowledge> {
  const response = await fetch(`${apiBase}/api/v1/library/${documentId}/knowledge/rules`, {
    method: "POST",
    headers: { "Content-Type": "application/json", ...authHeaders() },
    body: JSON.stringify({ sheet, column_name: columnName, statement }),
  });
  if (!response.ok) {
    throw new Error(await errorMessage(response, "That business rule could not be saved"));
  }
  return (await response.json()) as ExcelKnowledge;
}

export async function updateWorkbookRule(
  documentId: string,
  ruleId: string,
  status: string,
): Promise<ExcelKnowledge> {
  const response = await fetch(`${apiBase}/api/v1/library/${documentId}/knowledge/rules/${ruleId}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json", ...authHeaders() },
    body: JSON.stringify({ status }),
  });
  if (!response.ok) {
    throw new Error(await errorMessage(response, "That business rule could not be updated"));
  }
  return (await response.json()) as ExcelKnowledge;
}

export async function loadLibrary(space?: string): Promise<LibraryDocument[]> {
  const query = space ? `?space=${encodeURIComponent(space)}` : "";
  const response = await fetch(`${apiBase}/api/v1/library${query}`, { headers: authHeaders() });
  if (!response.ok) {
    throw new Error(await errorMessage(response, "Documents could not be loaded"));
  }
  return (await response.json()) as LibraryDocument[];
}

export async function uploadLibraryFile(file: File, space?: string): Promise<LibraryDocument> {
  const body = new FormData();
  body.append("file", file);
  if (space) {
    body.append("space", space);
  }
  const response = await fetch(`${apiBase}/api/v1/library`, {
    method: "POST",
    headers: authHeaders(),
    body,
  });
  if (!response.ok) {
    throw new Error(await errorMessage(response, "The file could not be read"));
  }
  return (await response.json()) as LibraryDocument;
}

export async function askLibrary(
  documentId: string,
  prompt: string,
  modelId: string,
  conversationId: string | null,
): Promise<LibraryAnswer> {
  const response = await fetch(`${apiBase}/api/v1/library/${documentId}/ask`, {
    method: "POST",
    headers: { "Content-Type": "application/json", ...authHeaders() },
    body: JSON.stringify({
      prompt,
      model_id: modelId,
      conversation_id: conversationId,
    }),
  });
  if (!response.ok) {
    throw new Error(await errorMessage(response, "The document chat failed"));
  }
  return (await response.json()) as LibraryAnswer;
}

export async function loadAdminLibrary(): Promise<LibraryDocument[]> {
  const response = await fetch(`${apiBase}/api/v1/admin/library`, { headers: authHeaders() });
  if (!response.ok) {
    throw new Error(await errorMessage(response, "Uploaded documents could not be loaded"));
  }
  return (await response.json()) as LibraryDocument[];
}

export async function loadDocumentAccess(documentId: string): Promise<DocumentAccess[]> {
  const response = await fetch(`${apiBase}/api/v1/admin/library/${documentId}/access`, {
    headers: authHeaders(),
  });
  if (!response.ok) {
    throw new Error(await errorMessage(response, "Access could not be loaded"));
  }
  return (await response.json()) as DocumentAccess[];
}

export async function grantDocumentAccess(
  documentId: string,
  userId: string,
  relation: string,
): Promise<void> {
  const response = await fetch(`${apiBase}/api/v1/admin/library/${documentId}/access`, {
    method: "POST",
    headers: { "Content-Type": "application/json", ...authHeaders() },
    body: JSON.stringify({ user_id: userId, relation }),
  });
  if (!response.ok) {
    throw new Error(await errorMessage(response, "Access could not be granted"));
  }
}

export async function revokeDocumentAccess(documentId: string, userId: string): Promise<void> {
  const response = await fetch(`${apiBase}/api/v1/admin/library/${documentId}/access/${userId}`, {
    method: "DELETE",
    headers: authHeaders(),
  });
  if (!response.ok) {
    throw new Error(await errorMessage(response, "Access could not be removed"));
  }
}
