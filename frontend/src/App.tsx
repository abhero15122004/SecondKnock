import { lazy, Suspense } from "react";
import { BrowserRouter, Navigate, Route, Routes } from "react-router-dom";
import { Layout } from "./components/Layout";
import { Loading } from "./components/ui";
import { ChatLauncherPage, ChatPage } from "./pages/ChatPage";
import { ConversationsPage } from "./pages/ConversationsPage";
import { SettingsPage } from "./pages/SettingsPage";
import { ShipmentDetailPage } from "./pages/ShipmentDetailPage";
import { ShipmentsPage } from "./pages/ShipmentsPage";

// Loaded separately because the chart library is large and only used here.
const DashboardPage = lazy(() =>
  import("./pages/DashboardPage").then((module) => ({ default: module.DashboardPage })),
);
const dashboard = (
  <Suspense fallback={<Loading />}>
    <DashboardPage />
  </Suspense>
);

export function App() {
  return (
    <BrowserRouter>
      <Routes>
        {/* What the customer sees: no operations menu or links. */}
        <Route path="/chat/:awb" element={<ChatPage />} />
        <Route element={<Layout />}>
          <Route index element={dashboard} />
          <Route path="/ops" element={dashboard} />
          <Route path="/ops/:awb" element={<ShipmentDetailPage />} />
          <Route path="/chat" element={<ChatLauncherPage />} />
          <Route path="/shipments" element={<ShipmentsPage />} />
          <Route path="/conversations" element={<ConversationsPage />} />
          <Route path="/settings" element={<SettingsPage />} />
          <Route path="*" element={<Navigate to="/" replace />} />
        </Route>
      </Routes>
    </BrowserRouter>
  );
}

export default App;
