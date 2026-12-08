import { Card, Image, Skeleton, Tag, Typography } from "antd";
import { useEffect, useState } from "react";

import type { AnswerPicture } from "../api/chat";
import { loadPdfPicture } from "../api/library";

function Picture({ documentId, picture }: { documentId: string; picture: AnswerPicture }) {
  const [source, setSource] = useState<string | null>(null);
  const [failed, setFailed] = useState<string | null>(null);

  useEffect(() => {
    let current: string | null = null;
    let cancelled = false;
    loadPdfPicture(documentId, picture.page, picture.index)
      .then((url) => {
        if (cancelled) {
          URL.revokeObjectURL(url);
          return;
        }
        current = url;
        setSource(url);
      })
      .catch((error: unknown) => {
        if (!cancelled) setFailed(error instanceof Error ? error.message : "The picture could not be loaded");
      });
    return () => {
      cancelled = true;
      if (current) URL.revokeObjectURL(current);
    };
  }, [documentId, picture.page, picture.index]);

  return (
    <Card
      size="small"
      style={{ width: 260 }}
      cover={
        source ? (
          <Image
            src={source}
            alt={`Picture on page ${picture.page}`}
            style={{ maxHeight: 180, objectFit: "contain", background: "#fff" }}
          />
        ) : failed ? (
          <Typography.Text type="danger" style={{ padding: 12 }}>
            {failed}
          </Typography.Text>
        ) : (
          <Skeleton.Image active style={{ width: 258, height: 120 }} />
        )
      }
    >
      <Tag>Page {picture.page}</Tag>
      {picture.description ? (
        <Typography.Paragraph style={{ margin: "6px 0 0", overflowWrap: "anywhere" }}>
          {picture.description}
        </Typography.Paragraph>
      ) : (
        <Typography.Text type="secondary" style={{ display: "block", marginTop: 6 }}>
          No description was written for this picture.
        </Typography.Text>
      )}
      {picture.description ? (
        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
          Description written by a model.
        </Typography.Text>
      ) : null}
    </Card>
  );
}

export function AnswerPictures({ documentId, pictures }: { documentId: string; pictures: AnswerPicture[] }) {
  if (pictures.length === 0) return null;
  return (
    <div
      aria-label="Pictures from the document"
      style={{ display: "flex", flexWrap: "wrap", gap: 12, marginTop: 8 }}
    >
      {pictures.map((picture) => (
        <Picture key={`${picture.page}-${picture.index}`} documentId={documentId} picture={picture} />
      ))}
    </div>
  );
}
