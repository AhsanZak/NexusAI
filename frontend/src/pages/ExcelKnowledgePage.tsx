import { Alert, Button, Card, Form, Input, Space, Switch, Table, Tag, Typography } from "antd";
import { useEffect, useState } from "react";
import { Link, useParams } from "react-router-dom";

import {
  addWorkbookRule,
  loadWorkbookKnowledge,
  updateWorkbookRelationship,
  updateWorkbookRule,
  type ExcelKnowledge,
} from "../api/library";

export function ExcelKnowledgePage() {
  const { space = "excel", documentId = "" } = useParams();
  const [knowledge, setKnowledge] = useState<ExcelKnowledge | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [sheet, setSheet] = useState("");
  const [columnName, setColumnName] = useState("");
  const [statement, setStatement] = useState("");

  useEffect(() => {
    if (!documentId) {
      return;
    }
    void loadWorkbookKnowledge(documentId)
      .then((result) => {
        setKnowledge(result);
        setError(null);
      })
      .catch((reason: unknown) => {
        setError(reason instanceof Error ? reason.message : "Workbook knowledge could not be loaded");
      });
  }, [documentId]);

  async function changeRelationship(id: string, approved: boolean) {
    const updated = await updateWorkbookRelationship(documentId, id, approved);
    setKnowledge(updated);
  }

  async function changeRule(id: string, status: string) {
    const updated = await updateWorkbookRule(documentId, id, status);
    setKnowledge(updated);
  }

  async function saveRule() {
    const updated = await addWorkbookRule(documentId, sheet, columnName, statement);
    setKnowledge(updated);
    setStatement("");
  }

  if (error) {
    return <Alert type="error" message={error} />;
  }
  if (!knowledge) {
    return <Typography.Paragraph>Reading the workbook knowledge space.</Typography.Paragraph>;
  }
  const sheets = knowledge.manifest.sheets ?? [];
  const findings = sheets.flatMap((item) => [
    ...(item.date_anomalies ?? []).map((note) => `${item.name}: ${note}`),
    ...(item.numeric_anomalies ?? []).map((note) => `${item.name}: ${note}`),
  ]);
  return (
    <Space direction="vertical" size="middle" style={{ width: "100%" }}>
      <Typography.Title level={3}>{knowledge.filename}</Typography.Title>
      <Typography.Paragraph>
        <Link to={`/knowledge/${space}?document=${documentId}`}>Back to the workbook</Link>
      </Typography.Paragraph>
      <Card>
        <Space wrap>
          <Tag color="blue">Version {knowledge.version_number}</Tag>
          <Tag>{knowledge.status}</Tag>
          <Typography.Text>Updated {knowledge.updated_at}</Typography.Text>
        </Space>
        <Typography.Paragraph>
          File hash {knowledge.file_hash}. {knowledge.manifest.sheet_count ?? sheets.length} worksheets,{" "}
          {knowledge.manifest.row_count ?? 0} populated rows. Indexing status is the upload report on the workbook page.
        </Typography.Paragraph>
        {(knowledge.changes.changes ?? []).map((change) => (
          <Typography.Paragraph key={change}>{change}</Typography.Paragraph>
        ))}
      </Card>
      <Card title="Worksheets">
        <Table
          size="small"
          pagination={false}
          rowKey="name"
          dataSource={sheets}
          columns={[
            { title: "Worksheet", dataIndex: "name" },
            { title: "Visibility", dataIndex: "visibility" },
            { title: "Rows", dataIndex: "rows" },
            { title: "Columns", render: (_value, row) => row.columns.length },
          ]}
        />
      </Card>
      <Card title="Column inventory">
        <Table
          size="small"
          rowKey={(row) => `${row.sheet}.${row.position}.${row.name}`}
          dataSource={sheets.flatMap((item) => item.columns.map((column) => ({ ...column, sheet: item.name })))}
          columns={[
            { title: "Worksheet", dataIndex: "sheet" },
            { title: "Position", dataIndex: "position" },
            { title: "Column", dataIndex: "name" },
            { title: "Type", dataIndex: "dtype" },
            { title: "Missing", dataIndex: "missing" },
            { title: "Unique", dataIndex: "unique" },
            {
              title: "Key",
              dataIndex: "primary_key",
              render: (value: boolean) => (value ? "candidate" : ""),
            },
          ]}
        />
      </Card>
      <Card title="Relationships">
        <Table
          size="small"
          rowKey="id"
          dataSource={knowledge.relationships}
          pagination={false}
          columns={[
            {
              title: "Link",
              render: (_value, row) =>
                `${row.source_sheet}.${row.source_column} → ${row.target_sheet}.${row.target_column}`,
            },
            { title: "Type", dataIndex: "relationship_type" },
            { title: "Matched", dataIndex: "matched_count" },
            { title: "Unmatched source", dataIndex: "unmatched_source" },
            { title: "Unmatched target", dataIndex: "unmatched_target" },
            { title: "Confidence", dataIndex: "confidence" },
            { title: "Validation", dataIndex: "validation_status" },
            {
              title: "Approved",
              render: (_value, row) => (
                <Switch
                  checked={row.approved}
                  onChange={(checked) => void changeRelationship(row.id, checked)}
                />
              ),
            },
          ]}
        />
      </Card>
      <Card title="Business rules">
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
              title: "Confirm",
              render: (_value, row) => (
                <Space>
                  <Button size="small" onClick={() => void changeRule(row.id, "confirmed")}>
                    Confirm
                  </Button>
                  <Button size="small" onClick={() => void changeRule(row.id, "rejected")}>
                    Reject
                  </Button>
                </Space>
              ),
            },
          ]}
        />
        <Form layout="vertical" style={{ marginTop: 16 }} onFinish={() => void saveRule()}>
          <Form.Item label="Worksheet">
            <Input value={sheet} onChange={(event) => setSheet(event.target.value)} />
          </Form.Item>
          <Form.Item label="Column">
            <Input value={columnName} onChange={(event) => setColumnName(event.target.value)} />
          </Form.Item>
          <Form.Item label="Rule">
            <Input.TextArea value={statement} onChange={(event) => setStatement(event.target.value)} />
          </Form.Item>
          <Button type="primary" htmlType="submit" disabled={!sheet || !columnName || !statement}>
            Save confirmed rule
          </Button>
        </Form>
      </Card>
      <Card title="Data-quality findings">
        {findings.length ? (
          findings.map((item) => <Typography.Paragraph key={item}>{item}</Typography.Paragraph>)
        ) : (
          <Typography.Paragraph>No date or numeric anomalies were recorded.</Typography.Paragraph>
        )}
      </Card>
      <Card title="Previous analyses">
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
