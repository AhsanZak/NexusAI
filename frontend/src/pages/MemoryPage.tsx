import { DeleteOutlined, EditOutlined, SearchOutlined } from "@ant-design/icons";
import {
  Alert,
  Button,
  Card,
  Col,
  Empty,
  Input,
  List,
  Popconfirm,
  Progress,
  Row,
  Space,
  Switch,
  Tag,
  Typography,
} from "antd";
import { useCallback, useEffect, useState, type ReactNode } from "react";
import { Link } from "react-router-dom";

import {
  addMemoryNote,
  approveMemoryNote,
  changeMemoryNote,
  changeMemorySettings,
  deleteMemoryNote,
  loadMemory,
  reviewMemoryNow,
  searchHistory,
  type HistoryResult,
  type MemoryList,
  type MemoryNote,
  type MemoryOverview,
} from "../api/memory";

const SOURCE: Record<string, string> = {
  user: "typed by you",
  chat: "you asked in a chat",
  review: "learned from your chats",
};

function when(value: string | null): string {
  return value ? new Date(value).toLocaleString() : "never";
}

export function MemoryPage() {
  const [overview, setOverview] = useState<MemoryOverview | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const refresh = useCallback(async () => {
    setOverview(await loadMemory());
  }, []);

  useEffect(() => {
    void refresh().catch((reason: unknown) => {
      setError(reason instanceof Error ? reason.message : "Your memory could not be loaded");
    });
  }, [refresh]);

  async function run(action: () => Promise<unknown>, done?: string) {
    setBusy(true);
    setMessage(null);
    try {
      await action();
      setError(null);
      await refresh();
      if (done) {
        setMessage(done);
      }
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "That did not work");
    } finally {
      setBusy(false);
    }
  }

  if (!overview) {
    return error ? <Alert type="error" showIcon message={error} /> : <Card loading />;
  }
  const { settings, last_review: review } = overview;

  return (
    <Space direction="vertical" size="middle" style={{ width: "100%" }}>
      <Typography.Title level={3} style={{ margin: 0 }}>
        My memory
      </Typography.Title>
      <Alert
        type="info"
        showIcon
        message="What the assistant remembers about you"
        description="These notes are private to your account. Every new chat starts by reading them, and a chat keeps the notes it started with, so what you save now is used from your next chat. The lists have a size limit and are never shortened for you: when one is full, merge or remove a note first."
      />
      {error ? <Alert type="error" showIcon message={error} closable onClose={() => setError(null)} /> : null}
      {message ? <Alert type="success" showIcon message={message} closable onClose={() => setMessage(null)} /> : null}

      <Row gutter={[16, 16]}>
        {overview.lists.map((list) => (
          <Col xs={24} lg={12} key={list.kind}>
            <NoteListCard list={list} busy={busy} run={run} />
          </Col>
        ))}
      </Row>

      {overview.pending.length ? (
        <Card title="Waiting for your approval">
          <List
            dataSource={overview.pending}
            renderItem={(note) => (
              <List.Item
                actions={[
                  <Button key="ok" type="link" disabled={busy} onClick={() => void run(() => approveMemoryNote(note.id), "The note was approved.")}>
                    Approve
                  </Button>,
                  <Button key="no" type="link" danger disabled={busy} onClick={() => void run(() => deleteMemoryNote(note.id))}>
                    Reject
                  </Button>,
                ]}
              >
                <List.Item.Meta
                  title={note.content}
                  description={`${note.kind === "user" ? "Profile" : "Memory"} · ${SOURCE[note.source] ?? note.source}`}
                />
              </List.Item>
            )}
          />
        </Card>
      ) : null}

      <Card title="Learning">
        <Space direction="vertical" size="middle" style={{ width: "100%" }}>
          <Space align="start">
            <Switch
              checked={settings.auto_learn}
              disabled={busy}
              onChange={(checked) => void run(() => changeMemorySettings({ auto_learn: checked }))}
            />
            <div>
              <Typography.Text strong>Learn from my chats</Typography.Text>
              <br />
              <Typography.Text type="secondary">
                After every {settings.review_interval} of your messages the assistant reviews them and saves anything
                lasting you said about yourself or how you want answers.{" "}
                {settings.auto_learn
                  ? `${settings.messages_until_review} more message${settings.messages_until_review === 1 ? "" : "s"} until the next review.`
                  : "Automatic reviews are off. Saying “remember …” in a chat still works."}
              </Typography.Text>
            </div>
          </Space>
          <Space align="start">
            <Switch
              checked={settings.write_approval}
              disabled={busy}
              onChange={(checked) => void run(() => changeMemorySettings({ write_approval: checked }))}
            />
            <div>
              <Typography.Text strong>Ask me before saving what it learns</Typography.Text>
              <br />
              <Typography.Text type="secondary">
                Learned and “remember” notes wait here for approval. Notes you type yourself are saved at once.
              </Typography.Text>
            </div>
          </Space>
          <div>
            <Typography.Text type="secondary">
              Last review: {when(review.at)}
              {review.status ? <Tag style={{ marginLeft: 8 }} color={review.status === "failed" ? "red" : review.status === "partial" ? "orange" : "green"}>{review.status}</Tag> : null}
              {review.detail ? ` ${review.detail}` : ""}
            </Typography.Text>
            <br />
            <Button
              style={{ marginTop: 8 }}
              loading={busy}
              onClick={() =>
                void run(async () => {
                  const result = await reviewMemoryNow();
                  setMessage(result.ran ? "The review finished." : "There was nothing new to review.");
                })
              }
            >
              Review my chats now
            </Button>
          </div>
        </Space>
      </Card>

      <HistorySearch />
    </Space>
  );
}

function NoteListCard({
  list,
  busy,
  run,
}: {
  list: MemoryList;
  busy: boolean;
  run: (action: () => Promise<unknown>, done?: string) => Promise<void>;
}) {
  const [draft, setDraft] = useState("");
  const [editing, setEditing] = useState<string | null>(null);
  const hint =
    list.kind === "user"
      ? "Who you are: your role, team, language, how you like answers."
      : "What to remember when helping you: corrections and working conventions.";

  async function save() {
    const text = draft.trim();
    if (!text) {
      return;
    }
    const id = editing;
    await run(async () => {
      await (id ? changeMemoryNote(id, text) : addMemoryNote(list.kind, text));
      setDraft("");
      setEditing(null);
    });
  }

  return (
    <Card title={list.kind === "user" ? "Profile" : "Memory notes"}>
      <Typography.Paragraph type="secondary">{hint}</Typography.Paragraph>
      <Progress
        percent={list.percent}
        status={list.percent >= 100 ? "exception" : "normal"}
        format={() => `${list.used.toLocaleString()} / ${list.limit.toLocaleString()} characters`}
      />
      {list.notes.length ? (
        <List
          size="small"
          dataSource={list.notes}
          renderItem={(note: MemoryNote) => (
            <List.Item
              actions={[
                <Button
                  key="edit"
                  type="text"
                  aria-label="Edit note"
                  icon={<EditOutlined />}
                  onClick={() => {
                    setEditing(note.id);
                    setDraft(note.content);
                  }}
                />,
                <Popconfirm key="del" title="Remove this note?" onConfirm={() => void run(() => deleteMemoryNote(note.id))}>
                  <Button type="text" danger aria-label="Remove note" icon={<DeleteOutlined />} />
                </Popconfirm>,
              ]}
            >
              <List.Item.Meta title={note.content} description={SOURCE[note.source] ?? note.source} />
            </List.Item>
          )}
        />
      ) : (
        <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="Nothing saved yet" />
      )}
      <Space.Compact style={{ width: "100%", marginTop: 12 }}>
        <Input.TextArea
          autoSize={{ minRows: 1, maxRows: 4 }}
          value={draft}
          placeholder={editing ? "Change this note" : "Add a note"}
          onChange={(event) => setDraft(event.target.value)}
        />
        <Button type="primary" loading={busy} onClick={() => void save()}>
          {editing ? "Update" : "Add"}
        </Button>
        {editing ? (
          <Button
            onClick={() => {
              setEditing(null);
              setDraft("");
            }}
          >
            Cancel
          </Button>
        ) : null}
      </Space.Compact>
    </Card>
  );
}

function highlighted(snippet: string): ReactNode[] {
  return snippet.split(/(«[^»]*»)/).map((part, index) =>
    part.startsWith("«") ? <mark key={index}>{part.slice(1, -1)}</mark> : <span key={index}>{part}</span>,
  );
}

function HistorySearch() {
  const [query, setQuery] = useState("");
  const [results, setResults] = useState<HistoryResult[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [searching, setSearching] = useState(false);

  async function search(value: string) {
    const text = value.trim();
    if (!text) {
      setResults(null);
      return;
    }
    setSearching(true);
    try {
      setResults(await searchHistory(text));
      setError(null);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "The search failed");
    } finally {
      setSearching(false);
    }
  }

  return (
    <Card title="Search my past chats">
      <Input.Search
        value={query}
        onChange={(event) => setQuery(event.target.value)}
        onSearch={(value) => void search(value)}
        loading={searching}
        enterButton={<SearchOutlined />}
        placeholder="Words from an earlier question or answer"
        allowClear
      />
      {error ? <Alert style={{ marginTop: 12 }} type="error" showIcon message={error} /> : null}
      {results ? (
        results.length ? (
          <List
            style={{ marginTop: 12 }}
            dataSource={results}
            renderItem={(hit) => {
              const link =
                hit.space && hit.document_id
                  ? `/knowledge/${hit.space}?document=${hit.document_id}&conversation=${hit.conversation_id}`
                  : null;
              return (
                <List.Item>
                  <List.Item.Meta
                    title={
                      <>
                        {link ? <Link to={link}>{hit.title}</Link> : hit.title}
                        <Tag style={{ marginLeft: 8 }}>{hit.role === "user" ? "you" : "assistant"}</Tag>
                        <Typography.Text type="secondary">{new Date(hit.created_at).toLocaleString()}</Typography.Text>
                      </>
                    }
                    description={highlighted(hit.snippet)}
                  />
                </List.Item>
              );
            }}
          />
        ) : (
          <Empty style={{ marginTop: 12 }} image={Empty.PRESENTED_IMAGE_SIMPLE} description="No chat of yours matches" />
        )
      ) : null}
    </Card>
  );
}
