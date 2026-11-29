# Excel workbook ingestion and analysis

Recorded: 2026-11-29.

This is the feature record for multi-sheet Excel question answering. It states why the previous path failed, what replaced it, which models take part, and how upload and question cost changed. PDF, Word, and image uploads are not part of this change.

## Why the old version was replaced

A complex ERP workbook was uploaded and the assistant said the file had no inventory data. Inventory and Products were in the file. The failure was in retrieval and calculation, not in the prompt.

The old path, in `backend/app/documents/extract.py` and `backend/app/services/library.py`:

1. openpyxl read every worksheet of an `.xlsx` file and joined them into one markdown document.
2. That document was split with the shared text splitter (`chunk_text` in `backend/app/documents/vectors.py`): about 900 characters for prose, and markdown tables kept only up to 4,000 characters before they were cut.
3. Each piece was embedded with **bge-m3** and stored on `document_chunks`.
4. On a question, a file of 12,000 characters or less was sent whole. A longer file sent only the **6** chunks closest to the question embedding.
5. The chat model estimated every number from those excerpts. There was no structured profile, no per-sheet index, and no calculation step.

The sample workbook `backend/tests/fixtures/complex_erp_rag_test_workbook.xlsx` is far larger than 12,000 characters. Sales alone is 1,200 data rows. The six closest chunks were Sales rows. Inventory and Products never reached the model, and the model reported that the workbook did not contain them. A later sheet can be parsed and still be invisible if the retrieval window never selects it.

## What this version does

Excel is three layers. The chat model explains a result. It does not compute the result.

| Layer | Code | What it does | Model |
| --- | --- | --- | --- |
| 1. Ingest and index | `backend/app/documents/excel_book.py` | Read every sheet, profile it, emit sheet-aware chunks, embed and store them | **bge-m3** (`bge-m3:latest`) |
| 2. Analyse | `backend/app/documents/excel_analysis.py` | Filter, join, group, and aggregate the stored rows | None. pandas only |
| 3. Explain | `ask_document` in `backend/app/services/library.py` | Turn the calculated figures into the answer | The chat model the person selected |

Accepted spreadsheet types are `.xlsx`, `.xls`, and `.csv`. `.xlsx` is read with openpyxl (`read_only=True`, `data_only=True`) so the workbook is not copied into a second in-memory workbook. `.xls` is read with xlrd. Hidden sheets are recorded with their `sheet_state`. Empty sheets are recorded and are not treated as a failed index.

Each chunk starts with `[[excel]]` and is stored whole. The shared splitter does not cut these chunks, so a column name stays on the same piece as its values. Chunk kinds:

- `excel-workbook`: one summary listing every sheet, including hidden and empty sheets.
- `excel-sheet`: one profile per sheet (row and column counts, names, types, samples, missing values, duplicates, numeric min/max/average/sum, date range, candidate keys).
- `excel-records`: groups of **8 data rows**. A 1,200-row sheet is about **150** record chunks, plus its sheet summary.

A record chunk looks like this:

```text
Workbook: ERP_Test.xlsx
Worksheet: Inventory
Rows: 2-9
Document type: excel-records

Product_ID: P1001
Product_Name: Laptop Pro 14
Warehouse: Jeddah
On_Hand_Qty: 14
Reorder_Level: 38
Unit_Cost_SAR: 4200
```

The ingestion report is written beside the upload as `{storage_name}.excel.json` after embedding finishes. It records sheets discovered, sheets processed, rows and chunks per sheet, chunks embedded, chunks stored, failed sheets and their errors, hidden sheets, empty sheets, and whether every non-empty sheet is searchable. Upload HTTP success is not treated as a complete index. `complete` is true only when there are no failed sheets and every non-empty sheet has chunks. The knowledge page shows this report on the open document. It is absent until the workbook is uploaded again with this version.

Relationships are inferred when two sheets share a column name and at least half of the smaller value set overlaps. A shared name without that overlap is reported as unvalidated and is not used as a join. Business rules are read from a sheet that has a field column and a note column, such as a data dictionary. They are not hardcoded for the sample file. Blank measure cells are dropped and named in the answer. They are not filled with zero.

Access is unchanged. `ensure_can_view` runs before the workbook is opened. OpenFGA and the document owner still decide who can read the file.

## Models used

Embeddings and chat are different models. Selecting a chat model does not change the embedding model. Embeddings always go to Ollama at `NEXUS_OLLAMA_BASE_URL` (default `http://192.168.100.11:11434`). The OpenAI key is not sent to Ollama.

| Role | Setting | Default model | Where it runs | Used for Excel? |
| --- | --- | --- | --- | --- |
| Embeddings | `NEXUS_OLLAMA_EMBED_MODEL` | **`bge-m3:latest`** | GPU Ollama, direct | Yes, at upload. Every workbook, sheet, and row-group chunk is embedded. Stored kind is `bge-m3` on `document_chunks.embedding` (JSONB). |
| Intent | `NEXUS_OLLAMA_INTENT_MODEL` | **`qwen3:8b`** | GPU Ollama `/api/chat`, direct | Yes, before retrieval. Returns `{intent, needs_documents}`. If it fails, keyword classification is used. `needs_documents: false` skips the workbook. |
| Chat, default | menu id `smart-ollama` | **`qwen3.8:27b`** via LiteLLM alias `openai/smart-ollama` | LiteLLM proxy `http://127.0.0.1:4000`, which calls the same GPU Ollama | Yes. This is `DEFAULT_MODEL`. The proxy can fall back to `openai/gpt-4o-mini`. The model explains the pandas result. Document chat raises the timeout to 180 seconds for this route. |
| Chat, Local Ollama | menu id `local-ollama` | **`qwen3.8:27b`** as `ollama/qwen3.8:27b` | GPU Ollama, direct (`NEXUS_OLLAMA_BASE_URL`), not the Ollama process on this PC | Yes, when the person picks it. Same explainer role. |
| Chat, LiteLLM | menu id `litellm` | proxy alias `openai/chat-default` | LiteLLM proxy, mapped to `ollama/qwen3.8:27b` | Yes, when the person picks it. |
| Chat, OpenAI | menu id `openai` | **`gpt-4o-mini`** as `openai/gpt-4o-mini` | OpenAI API | Yes, when the person picks it and the key has credit. It still explains pandas output. It does not replace bge-m3. |

`NEXUS_OLLAMA_CHAT_MODEL` defaults to `qwen3.8:27b`. Changing it changes Local Ollama, Smart Ollama, and the model behind the LiteLLM aliases. It does not change bge-m3 or `qwen3:8b`.

At question time, Excel chunk selection does **not** call bge-m3 again. `select_excel_chunks` uses the sheet name in the question, always includes the workbook summary and the matching sheet summaries, then ranks record chunks with a local term vector. If a named sheet is still missing, one chunk from that sheet is added. The bge-m3 vectors are still written at upload so the same table and the same embedding space stay valid for the rest of the library. PDF and Word questions still rank with a fresh bge-m3 embedding and keep the top 6 chunks.

LangSmith tracing is unchanged. Gateway chat calls, including the Excel explanation, are traced to the `nexusai` project when `LANGSMITH_API_KEY` is set. The pandas step is not a model call and does not create a generation by itself.

## How Excel performance changes

Upload takes longer and uses more storage on a large workbook. A 1,200-row Sales sheet becomes roughly 150 row-group chunks, and each chunk is embedded with **bge-m3**. Previously that sheet was one long table that later got cut into a few text pieces. More chunks means more embedding work at upload time, and the index grows with the number of rows. Embedding is one Ollama request per chunk to `bge-m3:latest`. A nine-sheet ERP file is dominated by the large sheets: Sales at about 150 record chunks, Procurement at about 23, and the smaller sheets (Inventory, Products, HR, Finance, Targets, the dictionary, and the cover sheet) add their own groups plus one summary each.

Questions that need a number are more reliable and usually cheaper for the chat model. Pandas reads the workbook and returns only the result (for example the replenishment total, or sales by branch and month). The whole sheet is not pasted into the prompt. The model still makes one chat call to explain that result, so the wait is pandas plus the same model call as before. That call uses whichever chat model is selected. The default is Smart Ollama (`qwen3.8:27b` through LiteLLM). Intent classification with `qwen3:8b` is a small extra call and is skipped when the keyword path is enough.

Search is aimed at the sheets named in the question. A large Sales sheet can no longer crowd Inventory and Products out of the answer. The prompt can be a bit larger on a multi-sheet question because the relevant sheet summaries and matching rows are included on purpose. The selector keeps the summaries plus enough record chunks to cover the named sheets (at least 8 pieces, and more when several sheets are named).

Blank cells stay blank. Missing stock is not turned into zero, so a total can be lower than a spreadsheet that treats blanks as zero. The answer says when that happened.

## What did not change

- PDF, Word, images, and other non-spreadsheet uploads still use `chunk_text` and bge-m3 top-6 retrieval. A short file of 12,000 characters or less is still sent whole. Excel skips that shortcut so a long workbook is not truncated to one blob.
- The shared splitter only keeps a block whole when the block starts with `[[excel]]`. PDF and Word text does not.
- One sentence was added to the document-chat system prompt for every file type: a worksheet listed in the workbook summary is present even when one excerpt omits it. It does not change how PDF or Word files are read.
- Authentication, OpenFGA, and document grants are the same gate as before.
- The ingestion report is still a JSON file next to the upload. Deleting the upload deletes that file. Workbook profiles, validated relationships, business rules, and execution audits are stored in PostgreSQL (`0012_excel_knowledge`) and are rebuilt from the stored file.
- The sample workbook and its expected answers are not hardcoded in production code. Tests load the fixture and recompute the expected totals independently.

## Files

- `backend/app/documents/excel_book.py` — read, profile, chunk, report, sheet-aware selection.
- `backend/app/documents/excel_analysis.py` — pandas operations and the explanation text.
- `backend/app/documents/extract.py` — `.xlsx` and `.xls` call `ingest_excel`.
- `backend/app/documents/vectors.py` — `[[excel]]` blocks are not re-split.
- `backend/app/services/library.py` — embed with bge-m3, write the report, select sheets, run pandas, then call the chat model.
- `backend/app/schemas/library.py` — `ExcelIngestion` on the document payload.
- `backend/app/knowledge/spaces.py` — `.xls` is an Excel-space extension, with `.xlsx` and `.csv`.
- `frontend/src/api/library.ts` and `frontend/src/pages/DocumentChatPage.tsx` — the index card.
- `backend/tests/test_excel_workbook.py` — completeness, retrieval, joins, replenishment, completed sales, targets, data quality, missing data, follow-up context, and access control.

## Branch sales and department finance (2026-11-29)

Two live questions still failed after the full-worksheet reader was added.

The sales question said “Exclude Returned and Cancelled.” The filter treated those words as a request to keep the named statuses, so all 1,200 Sales rows stayed. The same question also grouped by the revenue amount, because “revenue” appeared after “each.” That produced 558 groups. The chat model reported 558 as the number of retained transactions and filled in branch totals that were not calculated. The live log for that call is `rows_read=1200`, `rows_kept=1200`, `rows_excluded=0`.

The department question contains “missing.” That word selected the data-quality scan before any join, so HR and Finance were never aggregated. The model then answered from the retrieved excerpts.

A calculation now stays on the structured path. An explicit exclude list is applied, grouping uses only the column named after “each” or “by,” and a headcount-plus-budget question joins the complete people and finance worksheets. Retrieved excerpts are not sent to the model for these questions. If the calculation cannot be reconciled, the engine’s failure text is the answer.

## Full-dataset calculations (2026-11-29)

A follow-up question, “Calculate total completed sales revenue for each branch from January to November 2026”, was answered as if only 23 Sales rows existed (`S00949`–`S00971`). Those 23 rows were a retrieved excerpt. The worksheet has 1,200 Sales rows.

The workbook file was already re-read for analysis, so pandas was not literally given the 23-row excerpt. The calculation was still the wrong shape: one sum of a single column, with no branch grouping, no January–November filter, and no row-count metadata. The chat model then treated the retrieved excerpt as the population and said the data was insufficient.

Numerical questions now follow this path:

1. The stored workbook is opened after the document permission check. The document id is written on the `excel_analysis_source` log.
2. Business rules are read from the workbook, then filters run before any total. Completed-sales rules drop Returned and Cancelled. A named month range limits the date column.
3. When the question groups by a column (`each branch`, `by month`), every remaining row is grouped. Case and spacing variants such as `riyadh` and `Riyadh` are folded to the most common spelling, and both original spellings are reported.
4. Requested measures are calculated on that full filtered frame: transaction count, quantity, revenue, average transaction value, gross profit, and gross profit margin. Blank measures stay blank.
5. The result tells the chat model how many rows were read, kept, and excluded. Retrieved chunks stay in the prompt only as examples. bge-m3, the Ollama chat model, and the 8-row chunk size are unchanged.

The `excel_analysis` log records `source=stored_workbook`, `calculation_input=complete_worksheet`, `rows_read`, `rows_kept`, and `rows_excluded`.

## Remaining limits

- Merged cells are read from the top-left cell. Neighbors are empty.
- A formula with no cached value is empty because the reader uses `data_only=True`.
- The analytical planner matches the question to filters, joins, and aggregations. A phrasing that matches none of those falls back to the retrieved rows plus the chat model. A matched total, count, or group-by still runs on the full filtered worksheet.
- Rendered result tables are capped at 30 groups or sample rows. The totals themselves are computed on every filtered row before that cap.
- Follow-up context is attached when the question refers to an earlier branch, warehouse, product, or “there”.
- Workbooks uploaded before 2026-11-29 keep the old markdown chunks until they are uploaded again.
