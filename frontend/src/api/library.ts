import { authHeaders } from "../auth/session";
import type { AnswerStep } from "./chat";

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
  intelligence_status?: string;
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
  steps: AnswerStep[];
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
  file_bytes?: number;
  uploaded_at?: string;
  uploaded_by?: string;
  embedding_model?: string;
  chunk_count?: number;
  embedded_count?: number;
  persisted_count?: number;
  column_count?: number;
  sheet_count?: number;
  processing_status?: string;
  warnings?: string[];
}

export interface SheetColumn {
  name: string;
  position: number;
  dtype: string;
  non_null: number;
  missing: number;
  unique: number;
  samples: unknown[];
  description: string;
  warnings: string[];
}

export interface SheetPage {
  sheet: string;
  total: number;
  page: number;
  page_size: number;
  columns: SheetColumn[];
  rows: { excel_row: number; values: Record<string, unknown> }[];
}

export interface WorkbookAnalysis {
  version_number: number;
  narrative: string;
  facts: {
    kind: string;
    sheet: string;
    column: string;
    detail?: string;
    minimum?: number | string | null;
    maximum?: number | string | null;
    average?: number | null;
    total?: number | null;
    outlier_count?: number;
  }[];
  relationships: ExcelKnowledge["relationships"];
}

export interface WorkbookIndex {
  embedding_model: string;
  version_number: number;
  generated: number;
  persisted: number;
  embedded: number;
  pending: number;
  failed: number;
  status: string;
  missing_regions: string[];
  total: number;
  page: number;
  page_size: number;
  chunks: {
    chunk_index: number;
    sheet: string;
    kind: string;
    rows: string;
    embedded: boolean;
    content: string;
  }[];
  coverage: { sheet: string; chunks: number; embedded: number; row_ranges: string[] }[];
}

export interface WorkbookValidation {
  status: string;
  version_number: number;
  embedding_model: string;
  worksheets_in_file: number;
  worksheets_in_profile: number;
  rows_in_file: number;
  rows_in_profile: number;
  columns_in_file: number;
  columns_in_profile: number;
  chunks_generated: number;
  chunks_persisted: number;
  chunks_embedded: number;
  chunks_failed: number;
  chunks_pending: number;
  missing_regions: string[];
  failed_sheets: string[];
  warnings: string[];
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

export async function loadSheetRows(
  documentId: string,
  sheet: string,
  page: number,
  pageSize: number,
  query: string,
  sort: string,
  order: string,
  column: string,
  value: string,
): Promise<SheetPage> {
  const params = new URLSearchParams({
    sheet,
    page: String(page),
    page_size: String(pageSize),
    q: query,
    order,
  });
  if (sort) {
    params.set("sort", sort);
  }
  if (column && value) {
    params.set("column", column);
    params.set("value", value);
  }
  const response = await fetch(`${apiBase}/api/v1/library/${documentId}/knowledge/rows?${params}`, {
    headers: authHeaders(),
  });
  if (!response.ok) {
    throw new Error(await errorMessage(response, "Worksheet rows could not be loaded"));
  }
  return (await response.json()) as SheetPage;
}

export async function loadWorkbookAnalysis(documentId: string, interpret: boolean): Promise<WorkbookAnalysis> {
  const response = await fetch(
    `${apiBase}/api/v1/library/${documentId}/knowledge/analysis?interpret=${interpret ? "true" : "false"}`,
    { headers: authHeaders() },
  );
  if (!response.ok) {
    throw new Error(await errorMessage(response, "Workbook analysis could not be loaded"));
  }
  return (await response.json()) as WorkbookAnalysis;
}

export async function loadWorkbookIndex(documentId: string, page: number): Promise<WorkbookIndex> {
  const response = await fetch(
    `${apiBase}/api/v1/library/${documentId}/knowledge/index?page=${page}&page_size=20`,
    { headers: authHeaders() },
  );
  if (!response.ok) {
    throw new Error(await errorMessage(response, "The vector index could not be loaded"));
  }
  return (await response.json()) as WorkbookIndex;
}

export async function loadWorkbookValidation(documentId: string): Promise<WorkbookValidation> {
  const response = await fetch(`${apiBase}/api/v1/library/${documentId}/knowledge/validation`, {
    headers: authHeaders(),
  });
  if (!response.ok) {
    throw new Error(await errorMessage(response, "Workbook validation could not be loaded"));
  }
  return (await response.json()) as WorkbookValidation;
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

/** One picture of a PDF as an object URL. The caller releases it with URL.revokeObjectURL. */
export async function loadPdfPicture(documentId: string, page: number, index: number): Promise<string> {
  const response = await fetch(
    `${apiBase}/api/v1/library/${documentId}/pdf/pages/${page}/images/${index}`,
    { headers: authHeaders() },
  );
  if (!response.ok) {
    throw new Error(await errorMessage(response, "The picture could not be loaded"));
  }
  return URL.createObjectURL(await response.blob());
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

type StreamEvent =
  | { type: "step"; step: AnswerStep }
  | { type: "done"; answer: LibraryAnswer }
  | { type: "error"; status: number; detail: string };

export async function askLibraryStream(
  documentId: string,
  prompt: string,
  modelId: string,
  conversationId: string | null,
  onStep: (step: AnswerStep) => void,
): Promise<LibraryAnswer> {
  const response = await fetch(`${apiBase}/api/v1/library/${documentId}/ask/stream`, {
    method: "POST",
    headers: { "Content-Type": "application/json", ...authHeaders() },
    body: JSON.stringify({ prompt, model_id: modelId, conversation_id: conversationId }),
  });
  if (!response.ok || !response.body) {
    throw new Error(await errorMessage(response, "The document chat failed"));
  }
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffered = "";
  const finished: { answer: LibraryAnswer | null } = { answer: null };
  const handle = (line: string) => {
    if (!line.trim()) {
      return;
    }
    const event = JSON.parse(line) as StreamEvent;
    if (event.type === "step") {
      onStep(event.step);
    } else if (event.type === "done") {
      finished.answer = event.answer;
    } else {
      throw new Error(event.detail || "The document chat failed");
    }
  };
  for (;;) {
    const { done, value } = await reader.read();
    buffered += decoder.decode(value, { stream: !done });
    const lines = buffered.split("\n");
    buffered = lines.pop() ?? "";
    lines.forEach(handle);
    if (done) {
      break;
    }
  }
  handle(buffered);
  if (!finished.answer) {
    throw new Error("The answer was cut off before it finished. Ask again.");
  }
  return finished.answer;
}

export interface WorkbookNote {
  id: string;
  kind: string;
  title: string;
  body: string;
  sheet: string;
  created_by: string;
  indexed: boolean;
  embedding_model: string | null;
  created_at: string;
  updated_at: string;
}

export interface WorkbookNoteList {
  notes: WorkbookNote[];
  can_edit: boolean;
  embedding_model: string;
  unindexed: number;
}

export interface NoteInput {
  kind: string;
  title: string;
  body: string;
  sheet: string;
}

export interface CalculationTables {
  engine: string;
  model: string;
  tables: { sheet: string; table: string; rows: number; columns: { name: string; dtype: string }[] }[];
  unread: string[];
}

export async function loadWorkbookNotes(documentId: string): Promise<WorkbookNoteList> {
  const response = await fetch(`${apiBase}/api/v1/library/${documentId}/notes`, {
    headers: authHeaders(),
  });
  if (!response.ok) {
    throw new Error(await errorMessage(response, "The notes could not be loaded"));
  }
  return (await response.json()) as WorkbookNoteList;
}

export async function saveWorkbookNote(
  documentId: string,
  input: NoteInput,
  noteId?: string,
): Promise<WorkbookNote> {
  const response = await fetch(
    `${apiBase}/api/v1/library/${documentId}/notes${noteId ? `/${noteId}` : ""}`,
    {
      method: noteId ? "PATCH" : "POST",
      headers: { "Content-Type": "application/json", ...authHeaders() },
      body: JSON.stringify(input),
    },
  );
  if (!response.ok) {
    throw new Error(await errorMessage(response, "That note could not be saved"));
  }
  return (await response.json()) as WorkbookNote;
}

export async function deleteWorkbookNote(documentId: string, noteId: string): Promise<void> {
  const response = await fetch(`${apiBase}/api/v1/library/${documentId}/notes/${noteId}`, {
    method: "DELETE",
    headers: authHeaders(),
  });
  if (!response.ok) {
    throw new Error(await errorMessage(response, "That note could not be deleted"));
  }
}

export async function reindexWorkbookNotes(
  documentId: string,
): Promise<{ indexed: number; failed: number }> {
  const response = await fetch(`${apiBase}/api/v1/library/${documentId}/notes/reindex`, {
    method: "POST",
    headers: authHeaders(),
  });
  if (!response.ok) {
    throw new Error(await errorMessage(response, "The notes could not be indexed"));
  }
  return (await response.json()) as { indexed: number; failed: number };
}

export async function loadCalculationTables(documentId: string): Promise<CalculationTables> {
  const response = await fetch(`${apiBase}/api/v1/library/${documentId}/knowledge/tables`, {
    headers: authHeaders(),
  });
  if (!response.ok) {
    throw new Error(await errorMessage(response, "The calculation tables could not be loaded"));
  }
  return (await response.json()) as CalculationTables;
}

export interface PdfPageView {
  page: number;
  width: number;
  height: number;
  rotation: number;
  kind: "digital" | "scanned" | "graphics" | "blank";
  route: "native" | "ocr" | "none";
  quality: string | null;
  characters: number;
  images: number;
  image_dpi: number | null;
  source: string | null;
  status: "ready" | "pending" | "failed";
  error: string | null;
  notes: string[];
  warnings: string[];
  tables: number;
  blocks: number;
}

export interface PdfEnrichmentView {
  status: string;
  model: string;
  provenance: string;
  stale: boolean;
  source_complete: boolean;
  started_at: string | null;
  finished_at: string | null;
  progress: { done: number; total: number; stage: string };
  classification: Record<string, string | null> | null;
  sections: {
    id: string;
    title: string;
    parts: { pages: number[]; summary: string | null; status: string; error: string | null }[];
  }[];
  glossary: { term: string; definition: string; page: number }[];
  key_facts: { fact: string; page: number; grounded: boolean }[];
  relationships: { subject: string; relation: string; object: string; page: number }[];
  tables: { id: string; page: number; explanation: string | null; grounded: boolean }[];
  errors: { item: string; error: string }[];
  dropped: Record<string, number>;
  index: { status: string; items: number; error: string | null };
}

export interface PdfView {
  document_id: string;
  filename: string;
  can_edit: boolean;
  running: boolean;
  complete: boolean;
  summary: {
    pages: number;
    digital: number;
    scanned: number;
    graphics: number;
    blank: number;
    tables: number;
    images: number;
    headings: number;
    words: number;
    ocr_pages: number;
    ocr_ready: number;
    ocr_pending: number;
    ocr_failed: number;
    failed_pages: number;
    complete: boolean;
  };
  ocr: {
    engine: string | null;
    status: string;
    error: string | null;
    started_at: string | null;
    finished_at: string | null;
  };
  index: { status: string; chunks: number; embedded: number; error: string | null };
  metadata: Record<string, string>;
  pages: PdfPageView[];
  headings: { page: number; level: number; text: string; id: string }[];
  tables: { id: string; page: number; source: string; rows: number; columns: number; preview: string[][] }[];
  images: { page: number; id: string; width_px?: number; height_px?: number; decorative?: boolean }[];
  enrichment: PdfEnrichmentView | null;
}

export async function loadPdfView(documentId: string): Promise<PdfView> {
  const response = await fetch(`${apiBase}/api/v1/library/${documentId}/pdf`, {
    headers: authHeaders(),
  });
  if (!response.ok) {
    throw new Error(await errorMessage(response, "The PDF details could not be loaded"));
  }
  return (await response.json()) as PdfView;
}

export async function processPdf(documentId: string, step: "pages" | "enrichment"): Promise<void> {
  const response = await fetch(`${apiBase}/api/v1/library/${documentId}/pdf/process?step=${step}`, {
    method: "POST",
    headers: authHeaders(),
  });
  if (!response.ok) {
    throw new Error(await errorMessage(response, "The PDF could not be processed"));
  }
}
