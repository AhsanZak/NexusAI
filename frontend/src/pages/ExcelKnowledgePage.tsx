import { SendOutlined } from "@ant-design/icons";
import { Alert, Button, Card, Descriptions, Form, Input, Select, Space, Switch, Table, Tabs, Tag, Typography } from "antd";
import { useEffect, useState } from "react";
import { Link, useParams } from "react-router-dom";

import { deleteConversation, loadChatHistory, loadConversations, type AnswerStep, type ChatConversation, type ChatTurn } from "../api/chat";
import {
  addWorkbookRule,
  loadSheetRows,
  loadWorkbookAnalysis,
  loadWorkbookIndex,
  loadWorkbookKnowledge,
  loadWorkbookValidation,
  updateWorkbookRelationship,
  updateWorkbookRule,
  askLibraryStream,
  type ExcelKnowledge,
  type SheetPage,
  type WorkbookAnalysis,
  type WorkbookIndex,
  type WorkbookValidation,
} from "../api/library";
import { useChatModel } from "../chat/models";
import { LiveSteps } from "../components/AnswerSteps";
import { ChatHistory } from "../components/ChatHistory";
import { ConversationSidebar } from "../components/ConversationSidebar";
import { WorkbookNotes } from "../components/WorkbookNotes";

function bytes(value: number | undefined): string {
  const size = value ?? 0;
  if (size < 1024) {
    return `${size} B`;
  }
  if (size < 1024 * 1024) {
    return `${(size / 1024).toFixed(1)} KB`;
  }
  return `${(size / (1024 * 1024)).toFixed(1)} MB`;
}

function relationshipClass(approved: boolean, validation: string): string {
  if (approved && validation === "validated") {
    return "verified";
  }
  if (validation === "validated") {
    return "inferred";
  }
  return "suspected";
}

export function ExcelKnowledgePage() {
  const { space = "excel", documentId = "" } = useParams();
  const [knowledge, setKnowledge] = useState<ExcelKnowledge | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [sheetName, setSheetName] = useState("");
  const [page, setPage] = useState<SheetPage | null>(null);
  const [pageNumber, setPageNumber] = useState(1);
  const [pageSize, setPageSize] = useState(20);
  const [query, setQuery] = useState("");
  const [sort, setSort] = useState("");
  const [order, setOrder] = useState("asc");
  const [filterColumn, setFilterColumn] = useState("");
  const [filterValue, setFilterValue] = useState("");
  const [analysis, setAnalysis] = useState<WorkbookAnalysis | null>(null);
  const [index, setIndex] = useState<WorkbookIndex | null>(null);
  const [indexPage, setIndexPage] = useState(1);
  const [validation, setValidation] = useState<WorkbookValidation | null>(null);
  const [ruleSheet, setRuleSheet] = useState("");
  const [ruleColumn, setRuleColumn] = useState("");
  const [ruleText, setRuleText] = useState("");

  useEffect(() => {
    if (!documentId) {
      return;
    }
    void loadWorkbookKnowledge(documentId)
      .then((result) => {
        setKnowledge(result);
        const first = result.manifest.sheets?.find((item) => item.rows > 0)?.name ?? "";
        setSheetName(first);
        setError(null);
      })
      .catch((reason: unknown) => {
        setError(reason instanceof Error ? reason.message : "Workbook knowledge could not be loaded");
      });
  }, [documentId]);

  useEffect(() => {
    if (!documentId || !sheetName) {
      return;
    }
    void loadSheetRows(documentId, sheetName, pageNumber, pageSize, query, sort, order, filterColumn, filterValue)
      .then(setPage)
      .catch((reason: unknown) => {
        setError(reason instanceof Error ? reason.message : "Worksheet rows could not be loaded");
      });
  }, [documentId, sheetName, pageNumber, pageSize, query, sort, order, filterColumn, filterValue]);

  async function changeRelationship(id: string, approved: boolean) {
    setKnowledge(await updateWorkbookRelationship(documentId, id, approved));
  }

  async function changeRule(id: string, status: string) {
    setKnowledge(await updateWorkbookRule(documentId, id, status));
  }

  async function saveRule() {
    setKnowledge(await addWorkbookRule(documentId, ruleSheet, ruleColumn, ruleText));
    setRuleText("");
  }

  if (error) {
    return <Alert type="error" message={error} />;
  }
  if (!knowledge) {
    return <Typography.Paragraph>Reading the workbook workspace.</Typography.Paragraph>;
  }
  const sheets = knowledge.manifest.sheets ?? [];
  return (
    <Space direction="vertical" size="middle" style={{ width: "100%" }}>
      <Typography.Title level={3}>{knowledge.filename}</Typography.Title>
      <Link to={`/knowledge/${space}?document=${documentId}`}>Back to the document</Link>
      <Tabs
        items={[
          {
            key: "overview",
            label: "Overview",
            children: <Overview knowledge={knowledge} />,
          },
          {
            key: "sheets",
            label: "Worksheets",
            children: (
              <WorksheetExplorer
                sheets={sheets}
                sheetName={sheetName}
                page={page}
                pageNumber={pageNumber}
                pageSize={pageSize}
                filterColumn={filterColumn}
                filterValue={filterValue}
                onSheet={(name) => {
                  setSheetName(name);
                  setPageNumber(1);
                  setSort("");
                }}
                onSearch={(value) => {
                  setQuery(value);
                  setPageNumber(1);
                }}
                onFilter={(column, value) => {
                  setFilterColumn(column);
                  setFilterValue(value);
                  setPageNumber(1);
                }}
                onTable={(nextPage, nextSize, nextSort, nextOrder) => {
                  setPageNumber(nextPage);
                  setPageSize(nextSize);
                  setSort(nextSort);
                  setOrder(nextOrder);
                }}
              />
            ),
          },
          {
            key: "schema",
            label: "Schema",
            children: (
              <SchemaTab
                knowledge={knowledge}
                ruleSheet={ruleSheet}
                ruleColumn={ruleColumn}
                ruleText={ruleText}
                onRuleSheet={setRuleSheet}
                onRuleColumn={setRuleColumn}
                onRuleText={setRuleText}
                onSave={() => void saveRule()}
                onRelationship={(id, approved) => void changeRelationship(id, approved)}
                onRule={(id, status) => void changeRule(id, status)}
              />
            ),
          },
          {
            key: "notes",
            label: "Notes & formulas",
            children: (
              <WorkbookNotes
                documentId={documentId}
                sheetNames={sheets.filter((item) => item.rows > 0).map((item) => item.name)}
              />
            ),
          },
          {
            key: "analysis",
            label: "Analysis",
            children: (
              <AnalysisTab
                documentId={documentId}
                analysis={analysis}
                onLoad={(value) => setAnalysis(value)}
              />
            ),
          },
          {
            key: "index",
            label: "Vector index",
            children: (
              <IndexTab
                documentId={documentId}
                index={index}
                page={indexPage}
                onPage={setIndexPage}
                onLoad={setIndex}
              />
            ),
          },
          {
            key: "validation",
            label: "Validation",
            children: (
              <ValidationTab documentId={documentId} validation={validation} onLoad={setValidation} knowledge={knowledge} />
            ),
          },
          {
            key: "chat",
            label: "Chat",
            children: <WorkbookChat documentId={documentId} />,
          },
        ]}
      />
    </Space>
  );
}

function Overview({ knowledge }: { knowledge: ExcelKnowledge }) {
  const status = knowledge.processing_status ?? "incomplete";
  return (
    <Card>
      <Descriptions column={2} size="small">
        <Descriptions.Item label="Workbook">{knowledge.filename}</Descriptions.Item>
        <Descriptions.Item label="Version">{knowledge.version_number}</Descriptions.Item>
        <Descriptions.Item label="File size">{bytes(knowledge.file_bytes)}</Descriptions.Item>
        <Descriptions.Item label="Uploaded">{knowledge.uploaded_at}</Descriptions.Item>
        <Descriptions.Item label="Uploaded by">{knowledge.uploaded_by}</Descriptions.Item>
        <Descriptions.Item label="Status">
          <Tag color={status === "ready" ? "green" : "orange"}>{status}</Tag>
        </Descriptions.Item>
        <Descriptions.Item label="Worksheets">{knowledge.sheet_count}</Descriptions.Item>
        <Descriptions.Item label="Populated records">{knowledge.manifest.row_count ?? 0}</Descriptions.Item>
        <Descriptions.Item label="Columns">{knowledge.column_count}</Descriptions.Item>
        <Descriptions.Item label="Generated chunks">{knowledge.chunk_count}</Descriptions.Item>
        <Descriptions.Item label="Embedded chunks">{knowledge.embedded_count}</Descriptions.Item>
        <Descriptions.Item label="Persisted chunks">{knowledge.persisted_count}</Descriptions.Item>
        <Descriptions.Item label="Embedding model">{knowledge.embedding_model}</Descriptions.Item>
        <Descriptions.Item label="File hash">{knowledge.file_hash}</Descriptions.Item>
      </Descriptions>
      {(knowledge.warnings ?? []).length ? (
        <Alert
          style={{ marginTop: 16 }}
          type={status === "ready" ? "warning" : "error"}
          message="Data-quality and processing notes"
          description={(knowledge.warnings ?? []).join(" ")}
        />
      ) : (
        <Typography.Paragraph style={{ marginTop: 16 }}>No processing warnings were recorded.</Typography.Paragraph>
      )}
    </Card>
  );
}

function WorksheetExplorer({
  sheets,
  sheetName,
  page,
  pageNumber,
  pageSize,
  filterColumn,
  filterValue,
  onSheet,
  onSearch,
  onFilter,
  onTable,
}: {
  sheets: NonNullable<ExcelKnowledge["manifest"]["sheets"]>;
  sheetName: string;
  page: SheetPage | null;
  pageNumber: number;
  pageSize: number;
  filterColumn: string;
  filterValue: string;
  onSheet: (name: string) => void;
  onSearch: (value: string) => void;
  onFilter: (column: string, value: string) => void;
  onTable: (page: number, pageSize: number, sort: string, order: string) => void;
}) {
  const columns = page?.columns ?? [];
  return (
    <Space direction="vertical" size="middle" style={{ width: "100%" }}>
      <Table
        size="small"
        rowKey="name"
        pagination={false}
        dataSource={sheets}
        onRow={(record) => ({ onClick: () => onSheet(record.name) })}
        columns={[
          { title: "Worksheet", dataIndex: "name" },
          { title: "Visibility", dataIndex: "visibility" },
          { title: "Records", dataIndex: "rows" },
          { title: "Columns", render: (_value, row) => row.columns.length },
          { title: "Header row", render: () => 1 },
          {
            title: "Extraction",
            render: (_value, row) => (row.rows >= 0 ? "extracted" : "failed"),
          },
          { title: "Profile", render: (_value, row) => (row.columns.length || row.rows === 0 ? "profiled" : "missing") },
          { title: "Selected", render: (_value, row) => (row.name === sheetName ? "open" : "") },
        ]}
      />
      <Space wrap>
        <Input.Search allowClear placeholder="Search this worksheet" onSearch={onSearch} style={{ width: 280 }} />
        <Select
          allowClear
          placeholder="Filter column"
          style={{ width: 220 }}
          value={filterColumn || undefined}
          options={columns.map((column) => ({ value: column.name, label: column.name }))}
          onChange={(value) => onFilter(value ?? "", filterValue)}
        />
        <Input
          placeholder="Equals"
          value={filterValue}
          style={{ width: 180 }}
          onChange={(event) => onFilter(filterColumn, event.target.value)}
        />
      </Space>
      <Table
        size="small"
        rowKey="excel_row"
        scroll={{ x: "max-content" }}
        dataSource={page?.rows ?? []}
        pagination={{ current: pageNumber, pageSize, total: page?.total ?? 0, showSizeChanger: true }}
        onChange={(pagination, _filters, sorter) => {
          const active = Array.isArray(sorter) ? sorter[0] : sorter;
          onTable(
            pagination.current ?? 1,
            pagination.pageSize ?? pageSize,
            typeof active?.columnKey === "string" ? active.columnKey : "",
            active?.order === "descend" ? "desc" : "asc",
          );
        }}
        columns={[
          { title: "Excel row", dataIndex: "excel_row", fixed: "left", width: 110 },
          ...columns.map((column) => ({
            title: column.name,
            key: column.name,
            sorter: true,
            render: (_value: unknown, row: { values: Record<string, unknown> }) => {
              const cell = row.values[column.name];
              if (cell == null || cell === "") {
                return <Typography.Text type="secondary">blank</Typography.Text>;
              }
              if (column.dtype === "number" && typeof cell === "number") {
                return cell.toLocaleString();
              }
              return String(cell);
            },
          })),
        ]}
      />
      <Typography.Text type="secondary">{page?.total ?? 0} records match.</Typography.Text>
      <Table
        size="small"
        rowKey="name"
        pagination={false}
        dataSource={columns}
        columns={[
          { title: "Column", dataIndex: "name" },
          { title: "Position", dataIndex: "position" },
          { title: "Type", dataIndex: "dtype" },
          { title: "Non-null", dataIndex: "non_null" },
          { title: "Null", dataIndex: "missing" },
          { title: "Unique", dataIndex: "unique" },
          { title: "Examples", render: (_value, row) => row.samples.map(String).join(", ") },
          { title: "Description", dataIndex: "description" },
          { title: "Warnings", render: (_value, row) => row.warnings.join(", ") },
        ]}
      />
    </Space>
  );
}

function SchemaTab({
  knowledge,
  ruleSheet,
  ruleColumn,
  ruleText,
  onRuleSheet,
  onRuleColumn,
  onRuleText,
  onSave,
  onRelationship,
  onRule,
}: {
  knowledge: ExcelKnowledge;
  ruleSheet: string;
  ruleColumn: string;
  ruleText: string;
  onRuleSheet: (value: string) => void;
  onRuleColumn: (value: string) => void;
  onRuleText: (value: string) => void;
  onSave: () => void;
  onRelationship: (id: string, approved: boolean) => void;
  onRule: (id: string, status: string) => void;
}) {
  const keys = (knowledge.manifest.sheets ?? []).flatMap((sheet) =>
    sheet.columns.filter((column) => column.primary_key).map((column) => ({ sheet: sheet.name, column: column.name })),
  );
  return (
    <Space direction="vertical" size="middle" style={{ width: "100%" }}>
      <Card title="Candidate primary keys">
        <Table
          size="small"
          pagination={false}
          rowKey={(row) => `${row.sheet}.${row.column}`}
          dataSource={keys}
          columns={[
            { title: "Worksheet", dataIndex: "sheet" },
            { title: "Column", dataIndex: "column" },
          ]}
        />
      </Card>
      <Card title="Relationships">
        <Table
          size="small"
          rowKey="id"
          pagination={false}
          dataSource={knowledge.relationships}
          columns={[
            {
              title: "Link",
              render: (_value, row) => `${row.source_sheet}.${row.source_column} → ${row.target_sheet}.${row.target_column}`,
            },
            { title: "Cardinality", dataIndex: "relationship_type" },
            {
              title: "Class",
              render: (_value, row) => relationshipClass(row.approved, row.validation_status),
            },
            { title: "Confidence", dataIndex: "confidence" },
            {
              title: "Evidence",
              render: (_value, row) =>
                `${row.matched_count} shared values, ${row.unmatched_source} missing on the source, ${row.unmatched_target} missing on the target`,
            },
            {
              title: "Use in analysis",
              render: (_value, row) => (
                <Switch checked={row.approved} onChange={(checked) => onRelationship(row.id, checked)} />
              ),
            },
          ]}
        />
      </Card>
      <Card title="Business definitions">
        <Table
          size="small"
          rowKey="id"
          pagination={false}
          dataSource={knowledge.rules}
          columns={[
            { title: "Worksheet", dataIndex: "sheet" },
            { title: "Column", dataIndex: "column_name" },
            { title: "Statement", dataIndex: "statement" },
            { title: "Source", dataIndex: "source" },
            { title: "Status", dataIndex: "confirmation_status" },
            {
              title: "Review",
              render: (_value, row) => (
                <Space>
                  <Button size="small" onClick={() => onRule(row.id, "confirmed")}>Confirm</Button>
                  <Button size="small" onClick={() => onRule(row.id, "rejected")}>Reject</Button>
                </Space>
              ),
            },
          ]}
        />
        <Form layout="inline" style={{ marginTop: 16 }} onFinish={onSave}>
          <Form.Item>
            <Input placeholder="Worksheet" value={ruleSheet} onChange={(event) => onRuleSheet(event.target.value)} />
          </Form.Item>
          <Form.Item>
            <Input placeholder="Column" value={ruleColumn} onChange={(event) => onRuleColumn(event.target.value)} />
          </Form.Item>
          <Form.Item>
            <Input placeholder="Confirmed rule" value={ruleText} onChange={(event) => onRuleText(event.target.value)} />
          </Form.Item>
          <Button htmlType="submit" type="primary" disabled={!ruleSheet || !ruleColumn || !ruleText}>Save</Button>
        </Form>
      </Card>
    </Space>
  );
}

function AnalysisTab({
  documentId,
  analysis,
  onLoad,
}: {
  documentId: string;
  analysis: WorkbookAnalysis | null;
  onLoad: (value: WorkbookAnalysis) => void;
}) {
  const [interpreting, setInterpreting] = useState(false);
  useEffect(() => {
    if (analysis) {
      return;
    }
    void loadWorkbookAnalysis(documentId, false).then(onLoad);
  }, [analysis, documentId, onLoad]);
  return (
    <Space direction="vertical" size="middle" style={{ width: "100%" }}>
      <Button
        loading={interpreting}
        onClick={() => {
          setInterpreting(true);
          void loadWorkbookAnalysis(documentId, true)
            .then(onLoad)
            .finally(() => setInterpreting(false));
        }}
      >
        Interpret these facts with the chat model
      </Button>
      {analysis?.narrative ? <Typography.Paragraph>{analysis.narrative}</Typography.Paragraph> : null}
      <Table
        size="small"
        rowKey={(row) => `${row.kind}.${row.sheet}.${row.column}.${row.detail ?? ""}`}
        dataSource={analysis?.facts ?? []}
        columns={[
          { title: "Worksheet", dataIndex: "sheet" },
          { title: "Column", dataIndex: "column" },
          { title: "Finding", dataIndex: "kind" },
          { title: "Detail", dataIndex: "detail" },
          { title: "Minimum", dataIndex: "minimum" },
          { title: "Maximum", dataIndex: "maximum" },
          { title: "Average", dataIndex: "average", render: (value: number | null) => value?.toLocaleString?.() ?? "" },
          { title: "Total", dataIndex: "total", render: (value: number | null) => value?.toLocaleString?.() ?? "" },
          { title: "Outliers", dataIndex: "outlier_count" },
        ]}
      />
    </Space>
  );
}

function IndexTab({
  documentId,
  index,
  page,
  onPage,
  onLoad,
}: {
  documentId: string;
  index: WorkbookIndex | null;
  page: number;
  onPage: (page: number) => void;
  onLoad: (value: WorkbookIndex) => void;
}) {
  useEffect(() => {
    void loadWorkbookIndex(documentId, page).then(onLoad);
  }, [documentId, page, onLoad]);
  return (
    <Space direction="vertical" size="middle" style={{ width: "100%" }}>
      <Descriptions size="small" column={2}>
        <Descriptions.Item label="Status">{index?.status}</Descriptions.Item>
        <Descriptions.Item label="Embedding model">{index?.embedding_model}</Descriptions.Item>
        <Descriptions.Item label="Generated">{index?.generated ?? 0}</Descriptions.Item>
        <Descriptions.Item label="Persisted">{index?.persisted ?? 0}</Descriptions.Item>
        <Descriptions.Item label="Embedded">{index?.embedded ?? 0}</Descriptions.Item>
        <Descriptions.Item label="Pending">{index?.pending ?? 0}</Descriptions.Item>
        <Descriptions.Item label="Failed">{index?.failed ?? 0}</Descriptions.Item>
        <Descriptions.Item label="Missing regions">{(index?.missing_regions ?? []).join(", ") || "none"}</Descriptions.Item>
      </Descriptions>
      <Table
        size="small"
        rowKey="sheet"
        pagination={false}
        dataSource={index?.coverage ?? []}
        columns={[
          { title: "Source", dataIndex: "sheet" },
          { title: "Chunks", dataIndex: "chunks" },
          { title: "Embedded", dataIndex: "embedded" },
          { title: "Row ranges", render: (_value, row) => row.row_ranges.join(", ") },
        ]}
      />
      <Table
        size="small"
        rowKey="chunk_index"
        dataSource={index?.chunks ?? []}
        pagination={{ current: page, pageSize: 20, total: index?.total ?? 0 }}
        onChange={(pagination) => onPage(pagination.current ?? 1)}
        expandable={{ expandedRowRender: (row) => <Typography.Paragraph style={{ whiteSpace: "pre-wrap" }}>{row.content}</Typography.Paragraph> }}
        columns={[
          { title: "Chunk", dataIndex: "chunk_index" },
          { title: "Worksheet", dataIndex: "sheet" },
          { title: "Kind", dataIndex: "kind" },
          { title: "Rows", dataIndex: "rows" },
          { title: "Embedded", render: (_value, row) => (row.embedded ? "yes" : "no") },
        ]}
      />
    </Space>
  );
}

function ValidationTab({
  documentId,
  validation,
  onLoad,
  knowledge,
}: {
  documentId: string;
  validation: WorkbookValidation | null;
  onLoad: (value: WorkbookValidation) => void;
  knowledge: ExcelKnowledge;
}) {
  useEffect(() => {
    void loadWorkbookValidation(documentId).then(onLoad);
  }, [documentId, onLoad]);
  const rows = validation
    ? [
        ["Worksheets", validation.worksheets_in_file, validation.worksheets_in_profile],
        ["Populated rows", validation.rows_in_file, validation.rows_in_profile],
        ["Columns", validation.columns_in_file, validation.columns_in_profile],
        ["Chunks generated / persisted", validation.chunks_generated, validation.chunks_persisted],
        ["Chunks embedded / persisted", validation.chunks_embedded, validation.chunks_persisted],
      ]
    : [];
  return (
    <Space direction="vertical" size="middle" style={{ width: "100%" }}>
      <Tag color={validation?.status === "ready" ? "green" : "orange"}>{validation?.status ?? "checking"}</Tag>
      <Table
        size="small"
        pagination={false}
        rowKey="0"
        dataSource={rows}
        columns={[
          { title: "Check", render: (_value, row) => row[0] },
          { title: "Source", render: (_value, row) => row[1] },
          { title: "Recorded", render: (_value, row) => row[2] },
        ]}
      />
      {(validation?.warnings ?? []).map((warning) => (
        <Typography.Paragraph key={warning}>{warning}</Typography.Paragraph>
      ))}
      <Card title="Processing history">
        <Table
          size="small"
          rowKey="id"
          pagination={false}
          dataSource={knowledge.executions}
          columns={[
            { title: "Question", dataIndex: "question" },
            { title: "Validation", dataIndex: "validation_status" },
            { title: "When", dataIndex: "created_at" },
          ]}
        />
      </Card>
    </Space>
  );
}

function WorkbookChat({ documentId }: { documentId: string }) {
  const { modelId } = useChatModel();
  const [conversations, setConversations] = useState<ChatConversation[]>([]);
  const [conversationId, setConversationId] = useState<string | null>(null);
  const [history, setHistory] = useState<ChatTurn[]>([]);
  const [prompt, setPrompt] = useState("");
  const [asking, setAsking] = useState(false);
  const [liveSteps, setLiveSteps] = useState<AnswerStep[]>([]);
  const [pending, setPending] = useState("");
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    void loadConversations(documentId).then(setConversations);
  }, [documentId]);

  useEffect(() => {
    if (!conversationId) {
      setHistory([]);
      return;
    }
    void loadChatHistory(conversationId).then(setHistory);
  }, [conversationId]);

  async function onAsk() {
    if (!prompt.trim()) {
      return;
    }
    setAsking(true);
    setLiveSteps([]);
    setPending(prompt);
    try {
      const answer = await askLibraryStream(documentId, prompt, modelId, conversationId, (step) =>
        setLiveSteps((current) => [...current, step]),
      );
      setConversationId(answer.conversation_id);
      setConversations(await loadConversations(documentId));
      setHistory(await loadChatHistory(answer.conversation_id));
      setPrompt("");
      setError(null);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "The document chat failed");
    } finally {
      setAsking(false);
    }
  }

  return (
    <Card>
      {error ? <Alert type="error" message={error} style={{ marginBottom: 12 }} /> : null}
      <div className="chat-layout">
        <ConversationSidebar
          conversations={conversations}
          selectedId={conversationId}
          onSelect={setConversationId}
          onCreate={() => {
            setConversationId(null);
            setHistory([]);
            setPrompt("");
          }}
          onDelete={(id) => {
            void deleteConversation(id).then(() => loadConversations(documentId).then(setConversations));
            if (conversationId === id) {
              setConversationId(null);
              setHistory([]);
            }
          }}
        />
        <Space className="chat-panel" direction="vertical" size="middle">
          <ChatHistory messages={history} />
          {asking ? <LiveSteps question={pending} steps={liveSteps} /> : null}
          <Input.TextArea rows={3} value={prompt} onChange={(event) => setPrompt(event.target.value)} />
          <Button type="primary" icon={<SendOutlined />} loading={asking} disabled={!prompt.trim()} onClick={() => void onAsk()}>
            Ask
          </Button>
        </Space>
      </div>
    </Card>
  );
}
