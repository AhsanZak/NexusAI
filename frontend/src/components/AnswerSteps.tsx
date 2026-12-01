import { CheckCircleFilled, CloseCircleFilled, LoadingOutlined } from "@ant-design/icons";
import { Collapse, Tag, Typography } from "antd";

import type { AnswerStep } from "../api/chat";

function duration(step: AnswerStep): string | null {
  if (step.duration_ms === null || step.duration_ms < 50) {
    return null;
  }
  return step.duration_ms < 1000 ? `${step.duration_ms} ms` : `${(step.duration_ms / 1000).toFixed(1)} s`;
}

function StepList({ steps, running }: { steps: AnswerStep[]; running: boolean }) {
  return (
    <ol className="answer-steps" style={{ listStyle: "none", margin: 0, padding: 0 }}>
      {steps.map((step, index) => {
        const failed = step.status === "failed";
        const time = duration(step);
        return (
          <li key={index} style={{ display: "flex", gap: 8, padding: "4px 0" }}>
            <span style={{ color: failed ? "#cf1322" : "#389e0d", paddingTop: 2 }}>
              {failed ? <CloseCircleFilled /> : <CheckCircleFilled />}
            </span>
            <div style={{ minWidth: 0, flex: 1 }}>
              <div>
                <Typography.Text strong type={failed ? "danger" : undefined}>
                  {step.title}
                </Typography.Text>
                {time ? (
                  <Tag bordered={false} style={{ marginInlineStart: 8 }}>
                    {time}
                  </Tag>
                ) : null}
              </div>
              {step.detail ? (
                <Typography.Text type="secondary" style={{ display: "block", overflowWrap: "anywhere" }}>
                  {step.detail}
                </Typography.Text>
              ) : null}
              {step.code ? (
                <pre
                  aria-label={step.language === "sql" ? "SQL" : "Python"}
                  style={{
                    background: "#f6f8fa",
                    border: "1px solid #e1e4ea",
                    borderRadius: 6,
                    fontSize: 12,
                    margin: "4px 0 0",
                    maxHeight: 220,
                    overflow: "auto",
                    padding: "6px 8px",
                    whiteSpace: "pre-wrap",
                  }}
                >
                  {step.code}
                </pre>
              ) : null}
            </div>
          </li>
        );
      })}
      {running ? (
        <li style={{ display: "flex", gap: 8, padding: "4px 0" }}>
          <LoadingOutlined style={{ color: "#1677ff", paddingTop: 2 }} />
          <Typography.Text type="secondary">Working on the next step.</Typography.Text>
        </li>
      ) : null}
    </ol>
  );
}

export function AnswerSteps({ steps }: { steps: AnswerStep[] }) {
  if (steps.length === 0) {
    return null;
  }
  const failed = steps.filter((step) => step.status === "failed").length;
  return (
    <Collapse
      ghost
      size="small"
      style={{ marginTop: 6 }}
      items={[
        {
          key: "steps",
          label: (
            <Typography.Text type="secondary">
              How this was answered · {steps.length} step{steps.length === 1 ? "" : "s"}
              {failed ? ` · ${failed} failed` : ""}
            </Typography.Text>
          ),
          children: <StepList steps={steps} running={false} />,
        },
      ]}
    />
  );
}

export function LiveSteps({ question, steps }: { question: string; steps: AnswerStep[] }) {
  return (
    <div
      role="status"
      aria-live="polite"
      style={{ background: "#f0f5ff", border: "1px solid #d6e4ff", borderRadius: 8, padding: "10px 12px" }}
    >
      <Typography.Text strong>Working on: {question}</Typography.Text>
      <div style={{ marginTop: 6 }}>
        <StepList steps={steps} running />
      </div>
    </div>
  );
}
