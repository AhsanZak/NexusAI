import { Alert, Button, Card, Collapse, Descriptions, List, Progress, Space, Table, Tag, Typography } from "antd";
import { useCallback, useEffect, useRef, useState } from "react";

import { loadPdfView, processPdf, type PdfEnrichmentView, type PdfPageView, type PdfView } from "../api/library";

const POLL_MS = 4000;
const SCROLL = { maxHeight: 320, overflowY: "auto" } as const;

const STATUS_COLOUR: Record<string, string> = {
  ready: "green",
  done: "green",
  none: "default",
  pending: "gold",
  running: "blue",
  partial: "orange",
  failed: "red",
  interrupted: "red",
};

function pageLabel(pages: number[]): string {
  return pages[0] === pages[1] ? `page ${pages[0]}` : `pages ${pages[0]}-${pages[1]}`;
}

function PageTable({ pages }: { pages: PdfPageView[] }) {
  return (
    <Table
      size="small"
      rowKey="page"
      pagination={false}
      scroll={{ x: "max-content", y: 320 }}
      dataSource={pages}
      columns={[
        { title: "Page", dataIndex: "page", width: 64 },
        { title: "Kind", dataIndex: "kind" },
        { title: "Read with", render: (_value, page) => (page.route === "ocr" ? (page.source ?? "OCR") : page.route) },
        { title: "Quality", dataIndex: "quality", render: (value: string | null) => value ?? "-" },
        { title: "Characters", dataIndex: "characters" },
        { title: "Images", dataIndex: "images" },
        { title: "Tables", dataIndex: "tables" },
        { title: "Size (pt)", render: (_value, page) => `${Math.round(page.width)} x ${Math.round(page.height)}` },
        {
          title: "State",
          render: (_value, page) => (
            <Space direction="vertical" size={0}>
              <Tag color={STATUS_COLOUR[page.status]}>{page.status}</Tag>
              {page.error ? <Typography.Text type="danger">{page.error}</Typography.Text> : null}
              {[...page.notes, ...page.warnings].map((note) => (
                <Typography.Text key={note} type="secondary">
                  {note}
                </Typography.Text>
              ))}
            </Space>
          ),
        },
      ]}
    />
  );
}

function Enrichment({ state }: { state: PdfEnrichmentView }) {
  const described = state.classification
    ? Object.entries(state.classification).filter(([, value]) => value)
    : [];
  return (
    <Space direction="vertical" size="small" style={{ width: "100%" }}>
      <Alert
        type="info"
        showIcon
        message={`Written by ${state.model} from the document text. Check it against the pages.`}
      />
      {state.stale ? (
        <Alert type="warning" showIcon message="The text changed after this was written, so chat does not use it." />
      ) : null}
      {!state.source_complete ? (
        <Alert type="warning" showIcon message="Some pages had no text when this was written." />
      ) : null}
      {state.status === "running" ? (
        <Progress
          percent={Math.round((state.progress.done / Math.max(state.progress.total, 1)) * 100)}
          format={() => state.progress.stage}
        />
      ) : null}
      {state.errors.map((item) => (
        <Alert key={`${item.item}-${item.error}`} type="error" showIcon message={`${item.item}: ${item.error}`} />
      ))}
      {Object.values(state.dropped).some((count) => count > 0) ? (
        <Typography.Text type="secondary">
          Left out because the text did not support them:{" "}
          {Object.entries(state.dropped)
            .filter(([, count]) => count > 0)
            .map(([name, count]) => `${count} ${name.replace("_", " ")}`)
            .join(", ")}
          .
        </Typography.Text>
      ) : null}
      {described.length ? (
        <Descriptions size="small" column={1} bordered title="Document classification">
          {described.map(([key, value]) => (
            <Descriptions.Item key={key} label={key.replace("_", " ")}>
              {value}
            </Descriptions.Item>
          ))}
        </Descriptions>
      ) : null}
      <Collapse
        size="small"
        items={[
          {
            key: "sections",
            label: `Section summaries (${state.sections.reduce((total, section) => total + section.parts.length, 0)})`,
            children: (
              <List
                style={SCROLL}
                size="small"
                dataSource={state.sections.flatMap((section) =>
                  section.parts.map((part) => ({ title: section.title, ...part })),
                )}
                renderItem={(part) => (
                  <List.Item>
                    <Space direction="vertical" size={0}>
                      <Typography.Text strong>
                        {part.title} ({pageLabel(part.pages)})
                      </Typography.Text>
                      {part.status === "failed" ? (
                        <Typography.Text type="danger">{part.error}</Typography.Text>
                      ) : (
                        <Typography.Text>{part.summary}</Typography.Text>
                      )}
                    </Space>
                  </List.Item>
                )}
              />
            ),
          },
          {
            key: "glossary",
            label: `Glossary (${state.glossary.length})`,
            children: (
              <List
                style={SCROLL}
                size="small"
                dataSource={state.glossary}
                renderItem={(item) => (
                  <List.Item>
                    <Typography.Text>
                      <strong>{item.term}</strong>: {item.definition} (page {item.page})
                    </Typography.Text>
                  </List.Item>
                )}
              />
            ),
          },
          {
            key: "facts",
            label: `Key facts (${state.key_facts.length})`,
            children: (
              <List
                style={SCROLL}
                size="small"
                dataSource={state.key_facts}
                renderItem={(item) => (
                  <List.Item>
                    <Space wrap>
                      <Typography.Text>
                        {item.fact} (page {item.page})
                      </Typography.Text>
                      {item.grounded ? null : <Tag color="orange">number not in the text, not used in chat</Tag>}
                    </Space>
                  </List.Item>
                )}
              />
            ),
          },
          {
            key: "relationships",
            label: `Relationships (${state.relationships.length})`,
            children: (
              <List
                style={SCROLL}
                size="small"
                dataSource={state.relationships}
                renderItem={(item) => (
                  <List.Item>
                    <Typography.Text>
                      {item.subject} <Tag>{item.relation}</Tag> {item.object} (page {item.page})
                    </Typography.Text>
                  </List.Item>
                )}
              />
            ),
          },
          {
            key: "tables",
            label: `Table explanations (${state.tables.length})`,
            children: (
              <List
                style={SCROLL}
                size="small"
                dataSource={state.tables}
                renderItem={(item) => (
                  <List.Item>
                    <Space wrap>
                      <Typography.Text strong>Page {item.page}</Typography.Text>
                      <Typography.Text>{item.explanation ?? "No explanation was produced."}</Typography.Text>
                      {item.explanation && !item.grounded ? (
                        <Tag color="orange">number not in the table, not used in chat</Tag>
                      ) : null}
                    </Space>
                  </List.Item>
                )}
              />
            ),
          },
        ]}
      />
      <Typography.Text type="secondary">
        Chat search over these notes: {state.index.status}
        {state.index.error ? ` (${state.index.error})` : ` · ${state.index.items} notes indexed`}
      </Typography.Text>
    </Space>
  );
}

export function PdfInsights({ documentId, onChanged }: { documentId: string; onChanged?: () => void }) {
  const [view, setView] = useState<PdfView | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    try {
      setView(await loadPdfView(documentId));
      setError(null);
    } catch (reason) {
      setView(null);
      setError(reason instanceof Error ? reason.message : "The PDF details could not be loaded");
    }
  }, [documentId]);

  useEffect(() => {
    void load();
  }, [load]);

  const running = view?.running ?? false;
  useEffect(() => {
    if (!running) {
      return undefined;
    }
    const timer = window.setInterval(() => void load(), POLL_MS);
    return () => {
      window.clearInterval(timer);
    };
  }, [load, running]);

  const wasRunning = useRef(false);
  useEffect(() => {
    if (wasRunning.current && !running) {
      onChanged?.();
    }
    wasRunning.current = running;
  }, [onChanged, running]);

  async function start(step: "pages" | "enrichment") {
    setBusy(true);
    try {
      await processPdf(documentId, step);
      await load();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "The PDF could not be processed");
    } finally {
      setBusy(false);
    }
  }

  if (error && !view) {
    return <Alert type="error" showIcon message={error} style={{ marginTop: 16 }} />;
  }
  if (!view) {
    return null;
  }
  const { summary, ocr, index } = view;
  const unread = summary.ocr_pending + summary.ocr_failed + summary.failed_pages;
  const ocrPercent = summary.ocr_pages ? Math.round((summary.ocr_ready / summary.ocr_pages) * 100) : 100;
  return (
    <Card title={`How ${view.filename} was read`} size="small" style={{ marginTop: 16 }}>
      <Space direction="vertical" size="small" style={{ width: "100%" }}>
        {error ? <Alert type="error" showIcon message={error} /> : null}
        <Space wrap>
          <Tag>{summary.pages} pages</Tag>
          <Tag color="blue">{summary.digital} digital</Tag>
          <Tag color="purple">{summary.scanned} scanned</Tag>
          {summary.graphics ? <Tag>{summary.graphics} graphics only</Tag> : null}
          {summary.blank ? <Tag>{summary.blank} blank</Tag> : null}
          <Tag>{summary.headings} headings</Tag>
          <Tag>{summary.tables} tables</Tag>
          <Tag>{summary.images} images</Tag>
          <Tag>{summary.words} words</Tag>
        </Space>
        {view.complete ? (
          <Alert type="success" showIcon message="Every page was read and indexed." />
        ) : (
          <Alert
            type={running ? "info" : "warning"}
            showIcon
            message={
              running
                ? "Reading and indexing are running. Answers use only the pages read so far."
                : "Not every page is read and indexed yet. Answers may miss what is on the unread pages."
            }
          />
        )}
        {summary.ocr_pages ? (
          <Space direction="vertical" size={0} style={{ width: "100%" }}>
            <Space wrap>
              <Typography.Text strong>Scanned pages ({ocr.engine ?? "OCR"})</Typography.Text>
              <Tag color={STATUS_COLOUR[ocr.status]}>{ocr.status}</Tag>
              <Typography.Text type="secondary">
                {summary.ocr_ready} of {summary.ocr_pages} read
                {summary.ocr_failed ? `, ${summary.ocr_failed} failed` : ""}
              </Typography.Text>
            </Space>
            <Progress percent={ocrPercent} status={summary.ocr_failed ? "exception" : undefined} size="small" />
            {ocr.error ? <Typography.Text type="danger">{ocr.error}</Typography.Text> : null}
          </Space>
        ) : null}
        <Typography.Text type="secondary">
          Index: <Tag color={STATUS_COLOUR[index.status]}>{index.status}</Tag>
          {index.chunks} passages, {index.embedded} embedded
          {index.error ? ` (${index.error})` : ""}
        </Typography.Text>
        {view.can_edit ? (
          <Space wrap>
            <Button
              disabled={running || unread === 0}
              loading={busy}
              onClick={() => void start("pages")}
              title="Read the pages that have no text, then enrich the document"
            >
              Read unread pages
            </Button>
            <Button
              disabled={running}
              loading={busy}
              onClick={() => void start("enrichment")}
              title="Classify, summarise and extract facts again with Ollama"
            >
              Run enrichment again
            </Button>
          </Space>
        ) : null}
        <Collapse
          size="small"
          items={[
            { key: "pages", label: `Pages (${view.pages.length})`, children: <PageTable pages={view.pages} /> },
            {
              key: "headings",
              label: `Headings (${view.headings.length})`,
              children: (
                <List
                  style={SCROLL}
                  size="small"
                  dataSource={view.headings}
                  locale={{ emptyText: "No headings were found." }}
                  renderItem={(item) => (
                    <List.Item style={{ paddingLeft: 12 * item.level }}>
                      <Typography.Text>
                        {item.text} <Typography.Text type="secondary">page {item.page}</Typography.Text>
                      </Typography.Text>
                    </List.Item>
                  )}
                />
              ),
            },
            {
              key: "tables",
              label: `Tables (${view.tables.length})`,
              children: (
                <List
                  style={SCROLL}
                  size="small"
                  dataSource={view.tables}
                  locale={{ emptyText: "No tables were found." }}
                  renderItem={(item) => (
                    <List.Item>
                      <Space direction="vertical" size={2} style={{ width: "100%" }}>
                        <Typography.Text strong>
                          Page {item.page} · {item.rows} rows x {item.columns} columns · {item.source}
                        </Typography.Text>
                        <div style={{ overflowX: "auto" }}>
                          <table>
                            <tbody>
                              {item.preview.map((row, rowIndex) => (
                                <tr key={`${item.id}-${rowIndex}`}>
                                  {row.map((cell, cellIndex) => (
                                    <td key={`${item.id}-${rowIndex}-${cellIndex}`} style={{ padding: "2px 8px" }}>
                                      {cell}
                                    </td>
                                  ))}
                                </tr>
                              ))}
                            </tbody>
                          </table>
                        </div>
                        {item.rows > item.preview.length ? (
                          <Typography.Text type="secondary">
                            First {item.preview.length} of {item.rows} rows. All rows are in the search index.
                          </Typography.Text>
                        ) : null}
                      </Space>
                    </List.Item>
                  )}
                />
              ),
            },
            {
              key: "images",
              label: `Images (${view.images.length})`,
              children: (
                <List
                  style={SCROLL}
                  size="small"
                  dataSource={view.images}
                  locale={{ emptyText: "No images were found." }}
                  renderItem={(item) => (
                    <List.Item>
                      <Typography.Text>
                        Page {item.page}
                        {item.width_px ? ` · ${item.width_px} x ${item.height_px} px` : ""}
                        {item.decorative ? " · decorative" : ""}
                      </Typography.Text>
                    </List.Item>
                  )}
                />
              ),
            },
            {
              key: "enrichment",
              label: (
                <Space>
                  Ollama enrichment
                  {view.enrichment ? (
                    <Tag color={STATUS_COLOUR[view.enrichment.status]}>{view.enrichment.status}</Tag>
                  ) : (
                    <Tag>not run</Tag>
                  )}
                </Space>
              ),
              children: view.enrichment ? (
                <Enrichment state={view.enrichment} />
              ) : (
                <Typography.Text type="secondary">
                  Enrichment starts after the pages are read. Use "Run enrichment again" to start it.
                </Typography.Text>
              ),
            },
          ]}
        />
      </Space>
    </Card>
  );
}
