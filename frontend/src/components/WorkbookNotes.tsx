import { Alert, Button, Card, Form, Input, Popconfirm, Select, Space, Table, Tag, Typography } from "antd";
import { useCallback, useEffect, useState } from "react";

import {
  deleteWorkbookNote,
  loadCalculationTables,
  loadWorkbookNotes,
  reindexWorkbookNotes,
  saveWorkbookNote,
  type CalculationTables,
  type WorkbookNote,
  type WorkbookNoteList,
} from "../api/library";

const KINDS = [
  {
    value: "formula",
    label: "Calculation or formula",
    hint: "Net margin % = (Net_Revenue_USD - COGS_USD) / Net_Revenue_USD * 100",
  },
  {
    value: "definition",
    label: "Definition",
    hint: "A late order is one whose Delivery_Date is more than 3 days after Order_Date.",
  },
  {
    value: "context",
    label: "Context or description",
    hint: "This workbook is the 2025-2026 sales ledger. Amounts are in US dollars, net of tax.",
  },
  {
    value: "metadata",
    label: "Other metadata",
    hint: "Source system: SAP export, refreshed every Monday. Owner: Finance.",
  },
];

const KIND_COLOUR: Record<string, string> = {
  formula: "purple",
  definition: "blue",
  context: "green",
  metadata: "default",
};

interface Draft {
  kind: string;
  title: string;
  body: string;
  sheet: string;
}

const EMPTY: Draft = { kind: "formula", title: "", body: "", sheet: "" };

export function WorkbookNotes({ documentId, sheetNames }: { documentId: string; sheetNames: string[] }) {
  const [list, setList] = useState<WorkbookNoteList | null>(null);
  const [tables, setTables] = useState<CalculationTables | null>(null);
  const [draft, setDraft] = useState<Draft>(EMPTY);
  const [editing, setEditing] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [message, setMessage] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const refresh = useCallback(async () => {
    setList(await loadWorkbookNotes(documentId));
  }, [documentId]);

  useEffect(() => {
    void refresh().catch((reason: unknown) => {
      setError(reason instanceof Error ? reason.message : "The notes could not be loaded");
    });
    void loadCalculationTables(documentId)
      .then(setTables)
      .catch((reason: unknown) => {
        setError(reason instanceof Error ? reason.message : "The calculation tables could not be loaded");
      });
  }, [documentId, refresh]);

  async function save() {
    setSaving(true);
    setMessage(null);
    try {
      await saveWorkbookNote(
        documentId,
        { ...draft, title: draft.title.trim(), body: draft.body.trim() },
        editing ?? undefined,
      );
      setDraft(EMPTY);
      setEditing(null);
      setError(null);
      await refresh();
      setMessage(editing ? "The note was updated and indexed again." : "The note was saved and indexed.");
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "That note could not be saved");
    } finally {
      setSaving(false);
    }
  }

  async function remove(note: WorkbookNote) {
    try {
      await deleteWorkbookNote(documentId, note.id);
      if (editing === note.id) {
        setDraft(EMPTY);
        setEditing(null);
      }
      setError(null);
      await refresh();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "That note could not be deleted");
    }
  }

  async function indexNow() {
    try {
      const result = await reindexWorkbookNotes(documentId);
      setError(null);
      setMessage(
        result.failed
          ? `${result.failed} note(s) could not be indexed. The embedding server did not answer.`
          : `${result.indexed} note(s) indexed.`,
      );
      await refresh();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "The notes could not be indexed");
    }
  }

  const kind = KINDS.find((item) => item.value === draft.kind) ?? KINDS[0];
  const canEdit = list?.can_edit ?? false;

  return (
    <Space direction="vertical" size="middle" style={{ width: "100%" }}>
      <Alert
        type="info"
        showIcon
        message="Teach the calculation engine what the worksheets do not say"
        description="Add formulas, definitions and background about this workbook. Every note is indexed and sent with each calculation question, and the answer's steps show which notes were used."
      />
      {error ? <Alert type="error" showIcon message={error} closable onClose={() => setError(null)} /> : null}
      {message ? <Alert type="success" showIcon message={message} closable onClose={() => setMessage(null)} /> : null}
      {list && list.unindexed > 0 ? (
        <Alert
          type="warning"
          showIcon
          message={`${list.unindexed} note(s) are not indexed with ${list.embedding_model}.`}
          description="Unindexed notes are still sent while all notes fit, but they cannot be ranked for a large set."
          action={
            canEdit ? (
              <Button size="small" onClick={() => void indexNow()}>
                Index now
              </Button>
            ) : null
          }
        />
      ) : null}

      {canEdit ? (
        <Card title={editing ? "Edit note" : "Add a note"} size="small">
          <Form layout="vertical" onFinish={() => void save()}>
            <Space wrap align="start" style={{ width: "100%" }}>
              <Form.Item label="Type" style={{ minWidth: 220 }}>
                <Select
                  value={draft.kind}
                  options={KINDS.map(({ value, label }) => ({ value, label }))}
                  onChange={(value) => setDraft({ ...draft, kind: value })}
                />
              </Form.Item>
              <Form.Item label="Worksheet (optional)" style={{ minWidth: 220 }}>
                <Select
                  allowClear
                  placeholder="Whole workbook"
                  value={draft.sheet || undefined}
                  options={sheetNames.map((name) => ({ value: name, label: name }))}
                  onChange={(value) => setDraft({ ...draft, sheet: value ?? "" })}
                />
              </Form.Item>
            </Space>
            <Form.Item label="Title" required>
              <Input
                maxLength={200}
                value={draft.title}
                placeholder="Net margin percentage"
                onChange={(event) => setDraft({ ...draft, title: event.target.value })}
              />
            </Form.Item>
            <Form.Item
              label="Description"
              required
              extra="Use the table and column names listed below, so the formula can be applied exactly."
            >
              <Input.TextArea
                rows={4}
                maxLength={4000}
                showCount
                value={draft.body}
                placeholder={kind.hint}
                onChange={(event) => setDraft({ ...draft, body: event.target.value })}
              />
            </Form.Item>
            <Space>
              <Button
                type="primary"
                htmlType="submit"
                loading={saving}
                disabled={!draft.title.trim() || !draft.body.trim()}
              >
                {editing ? "Update note" : "Save note"}
              </Button>
              {editing ? (
                <Button
                  onClick={() => {
                    setDraft(EMPTY);
                    setEditing(null);
                  }}
                >
                  Cancel
                </Button>
              ) : null}
            </Space>
          </Form>
        </Card>
      ) : (
        <Alert type="info" message="Only the owner of this workbook can add or change its notes." />
      )}

      <Card title={`Notes (${list?.notes.length ?? 0})`} size="small">
        <Table
          size="small"
          rowKey="id"
          pagination={false}
          dataSource={list?.notes ?? []}
          locale={{ emptyText: "No notes yet." }}
          columns={[
            {
              title: "Type",
              render: (_value, note: WorkbookNote) => (
                <Tag color={KIND_COLOUR[note.kind]}>
                  {KINDS.find((item) => item.value === note.kind)?.label ?? note.kind}
                </Tag>
              ),
            },
            { title: "Title", dataIndex: "title" },
            { title: "Worksheet", render: (_value, note: WorkbookNote) => note.sheet || "Whole workbook" },
            {
              title: "Description",
              render: (_value, note: WorkbookNote) => (
                <Typography.Paragraph style={{ margin: 0, whiteSpace: "pre-wrap" }}>{note.body}</Typography.Paragraph>
              ),
            },
            {
              title: "Index",
              render: (_value, note: WorkbookNote) =>
                note.indexed ? <Tag color="green">Indexed</Tag> : <Tag color="orange">Not indexed</Tag>,
            },
            {
              title: "",
              render: (_value, note: WorkbookNote) =>
                canEdit ? (
                  <Space>
                    <Button
                      size="small"
                      onClick={() => {
                        setEditing(note.id);
                        setDraft({ kind: note.kind, title: note.title, body: note.body, sheet: note.sheet });
                        setMessage(null);
                      }}
                    >
                      Edit
                    </Button>
                    <Popconfirm title="Delete this note?" onConfirm={() => void remove(note)}>
                      <Button size="small" danger>
                        Delete
                      </Button>
                    </Popconfirm>
                  </Space>
                ) : null,
            },
          ]}
        />
      </Card>

      <Card
        title="Tables the calculation engine reads"
        size="small"
        extra={tables ? <Typography.Text type="secondary">{tables.engine} · {tables.model}</Typography.Text> : null}
      >
        <Typography.Paragraph type="secondary">
          Each worksheet is loaded in full as one table. Every row and column is available to a formula.
        </Typography.Paragraph>
        <Table
          size="small"
          rowKey="table"
          pagination={false}
          dataSource={tables?.tables ?? []}
          loading={!tables}
          expandable={{
            expandedRowRender: (row) => (
              <Typography.Text style={{ overflowWrap: "anywhere" }}>
                {row.columns.map((column) => `${column.name} (${column.dtype})`).join(", ")}
              </Typography.Text>
            ),
          }}
          columns={[
            { title: "Worksheet", dataIndex: "sheet" },
            { title: "Table name", dataIndex: "table", render: (value: string) => <code>{value}</code> },
            { title: "Rows", dataIndex: "rows", render: (value: number) => value.toLocaleString() },
            { title: "Columns", render: (_value, row) => row.columns.length },
          ]}
        />
        {tables && tables.unread.length > 0 ? (
          <Alert
            style={{ marginTop: 8 }}
            type="warning"
            showIcon
            message={`These worksheets could not be read: ${tables.unread.join(", ")}.`}
          />
        ) : null}
      </Card>
    </Space>
  );
}
