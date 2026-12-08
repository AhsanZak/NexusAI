import {
  ApartmentOutlined,
  BarChartOutlined,
  BugOutlined,
  BulbOutlined,
  DashboardOutlined,
  FileSearchOutlined,
  MenuOutlined,
  ReadOutlined,
  RobotOutlined,
  TeamOutlined,
  UserOutlined,
} from "@ant-design/icons";
import { Alert, Button, Card, Drawer, Layout, Menu, Typography } from "antd";
import { useEffect, useState, type ReactNode } from "react";
import { Link, Navigate, Route, Routes, useLocation } from "react-router-dom";

import { featureAllowed, loadMyAccess, type MyAccess } from "../api/access";
import { loadSession } from "../auth/session";
import { ChatModelProvider } from "../chat/models";
import { CurrentUser } from "../components/CurrentUser";
import { KnowledgeDashboard } from "../components/KnowledgeDashboard";
import { ModelRouteBar } from "../components/ModelRouteBar";
import { AdminPage } from "../pages/AdminPage";
import { AnalyticsPage } from "../pages/AnalyticsPage";
import { AssistantPage } from "../pages/AssistantPage";
import { DebugPage } from "../pages/DebugPage";
import { DocumentChatPage } from "../pages/DocumentChatPage";
import { ExcelKnowledgePage } from "../pages/ExcelKnowledgePage";
import { DocumentsPage } from "../pages/DocumentsPage";
import { MemberHomePage } from "../pages/MemberHomePage";
import { MemoryPage } from "../pages/MemoryPage";
import { OverviewPage } from "../pages/OverviewPage";
import { PlaceholderPage } from "../pages/PlaceholderPage";
import { useNarrow } from "../ui/useNarrow";

const { Header, Sider, Content } = Layout;

export function AppShell() {
  const location = useLocation();
  const session = loadSession();
  const admin = session?.user.role === "super_admin";
  const narrow = useNarrow();
  const [collapsed, setCollapsed] = useState(false);
  const [navOpen, setNavOpen] = useState(false);
  const [access, setAccess] = useState<MyAccess | null>(null);
  const [accessReady, setAccessReady] = useState(admin);

  useEffect(() => {
    if (admin) {
      return;
    }
    void loadMyAccess()
      .then((result) => {
        setAccess(result);
        setAccessReady(true);
      })
      .catch(() => setAccessReady(true));
  }, [admin]);

  useEffect(() => {
    setNavOpen(false);
  }, [location.pathname]);

  const canModel = featureAllowed(access, "feature:ai-model", admin);
  const canAnalysis = featureAllowed(access, "feature:analysis", admin);
  const items = navItems(admin, canModel, canAnalysis);
  const selected = location.pathname.startsWith("/knowledge")
    ? "/knowledge"
    : items.some((item) => item.key === location.pathname)
      ? location.pathname
      : "/";

  return (
    <ChatModelProvider>
    <Layout className="app-shell">
      {narrow ? (
        <Drawer
          className="nav-drawer"
          title="NexusAI"
          placement="left"
          width={280}
          open={navOpen}
          onClose={() => setNavOpen(false)}
        >
          <Menu
            mode="inline"
            selectedKeys={[selected]}
            items={items}
            style={{ borderInlineEnd: "none" }}
            onClick={() => setNavOpen(false)}
          />
        </Drawer>
      ) : (
        <Sider collapsible collapsed={collapsed} onCollapse={setCollapsed} theme="light" width={220}>
          <Typography.Title level={4} style={{ margin: "16px 20px" }}>
            {collapsed ? "N" : "NexusAI"}
          </Typography.Title>
          <Menu mode="inline" selectedKeys={[selected]} items={items} />
        </Sider>
      )}
      <Layout className="app-main">
        <Header className="app-header">
          <div className="app-header-bar">
            {narrow ? (
              <Button
                className="nav-toggle"
                type="text"
                aria-label="Open menu"
                icon={<MenuOutlined />}
                onClick={() => setNavOpen(true)}
              />
            ) : null}
            <div className="app-header-models">
              <ModelRouteBar />
            </div>
            <CurrentUser />
          </div>
        </Header>
        <Content className="app-content">
          <Routes>
            <Route path="/" element={admin ? <OverviewPage /> : <MemberHomePage />} />
            <Route path="/documents" element={<DocumentsPage />} />
            <Route path="/memory" element={<MemoryPage />} />
            <Route path="/knowledge" element={<KnowledgeDashboard />} />
            <Route path="/knowledge/:space/workbook/:documentId" element={<ExcelKnowledgePage />} />
            <Route path="/knowledge/:space" element={<DocumentChatPage />} />
            <Route path="/library" element={<Navigate to="/knowledge" replace />} />
            <Route
              path="/assistant"
              element={
                <Gated
                  ready={accessReady}
                  allowed={canModel}
                  title="AI model"
                  message="You are signed in as a member. The AI model permission is not granted for this account."
                >
                  <AssistantPage />
                </Gated>
              }
            />
            <Route
              path="/analytics"
              element={
                <Gated
                  ready={accessReady}
                  allowed={canAnalysis}
                  title="Analysis"
                  message="You are signed in as a member. Analysis permission is not granted for this account."
                >
                  <AnalyticsPage />
                </Gated>
              }
            />
            <Route
              path="/agents"
              element={
                admin ? (
                  <PlaceholderPage
                    title="AI agents"
                    milestone="Research, analyst, and report agents with an approval gate"
                  />
                ) : (
                  <Denied title="Agents" message="Agents stay on the admin menu." />
                )
              }
            />
            <Route
              path="/admin"
              element={
                admin ? (
                  <AdminPage />
                ) : (
                  <Denied
                    title="Admin"
                    message="Only a super admin can add members and change OpenFGA permissions."
                  />
                )
              }
            />
            <Route
              path="/debug"
              element={
                admin ? (
                  <DebugPage />
                ) : (
                  <Denied title="Model status" message="Model status stays on the admin menu." />
                )
              }
            />
          </Routes>
        </Content>
      </Layout>
    </Layout>
    </ChatModelProvider>
  );
}

function navItems(admin: boolean, canModel: boolean, canAnalysis: boolean) {
  const link = (to: string, text: string) => <Link to={to}>{text}</Link>;
  const items: { key: string; icon: ReactNode; label: ReactNode }[] = admin
    ? [
        { key: "/", icon: <DashboardOutlined />, label: link("/", "Overview") },
        { key: "/knowledge", icon: <ReadOutlined />, label: link("/knowledge", "Knowledge") },
        { key: "/documents", icon: <FileSearchOutlined />, label: link("/documents", "Documents") },
        { key: "/memory", icon: <BulbOutlined />, label: link("/memory", "My memory") },
        { key: "/assistant", icon: <RobotOutlined />, label: link("/assistant", "Assistant") },
        { key: "/analytics", icon: <BarChartOutlined />, label: link("/analytics", "Analysis") },
        { key: "/agents", icon: <ApartmentOutlined />, label: link("/agents", "Agents") },
        { key: "/admin", icon: <TeamOutlined />, label: link("/admin", "Admin") },
        { key: "/debug", icon: <BugOutlined />, label: link("/debug", "Model status") },
      ]
    : [
        { key: "/", icon: <UserOutlined />, label: link("/", "My page") },
        { key: "/knowledge", icon: <ReadOutlined />, label: link("/knowledge", "Knowledge") },
        { key: "/documents", icon: <FileSearchOutlined />, label: link("/documents", "Documents") },
        { key: "/memory", icon: <BulbOutlined />, label: link("/memory", "My memory") },
      ];
  if (!admin && canModel) {
    items.push({ key: "/assistant", icon: <RobotOutlined />, label: link("/assistant", "Assistant") });
  }
  if (!admin && canAnalysis) {
    items.push({
      key: "/analytics",
      icon: <BarChartOutlined />,
      label: link("/analytics", "Analysis"),
    });
  }
  return items;
}

function Gated({
  ready,
  allowed,
  title,
  message,
  children,
}: {
  ready: boolean;
  allowed: boolean;
  title: string;
  message: string;
  children: ReactNode;
}) {
  if (!ready) {
    return <Card loading />;
  }
  if (!allowed) {
    return <Alert type="warning" showIcon message={title} description={message} />;
  }
  return children;
}

function Denied({ title, message }: { title: string; message: string }) {
  return <Alert type="warning" showIcon message={title} description={message} />;
}
