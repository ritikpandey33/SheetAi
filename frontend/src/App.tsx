import { BrowserRouter, Routes, Route, useParams } from 'react-router-dom';
import { useEffect } from 'react';
import { LoginPage } from './pages/LoginPage';
import { RegisterPage } from './pages/RegisterPage';
import { SheetPage } from './pages/SheetPage';
import { ProjectsPage } from './pages/ProjectsPage';
import { ProjectPage } from './pages/ProjectPage';
import { SettingsPage } from './pages/SettingsPage';
import { WorkflowsPage } from './pages/WorkflowsPage';
import { RunPage } from './pages/RunPage';
import { ActivityPage } from './pages/ActivityPage';
import { BuilderPage } from './pages/BuilderPage';
import { UploadLinkPage } from './pages/UploadLinkPage';
import { ReconciliationsPage } from './pages/ReconciliationsPage';
import { ReconciliationPage } from './pages/ReconciliationPage';
import { AssistantPanel } from './components/workflows/AssistantPanel';
import { ProtectedRoute } from './components/ProtectedRoute';
import { Layout } from './components/Layout';
import UniverTest from './pages/UniverTest';
import BenchPage from './pages/BenchPage';
import WindowedBenchPage from './pages/WindowedBenchPage';
import { useUserStore } from './stores/userStore';

/** A workflow screen with the assistant beside it. The assistant's subject is
 *  whatever the URL names: a file, a workflow, or all of them. */
const WithAssistant = ({ children }: { children: React.ReactNode }) => {
  const { workflowId, runId } = useParams();
  return (
    <div className="flex flex-1 min-h-0 min-w-0">
      {children}
      <AssistantPanel workflowId={workflowId} runId={runId} />
    </div>
  );
};

function App() {
  const fetchUser = useUserStore((state) => state.fetchUser);

  // On mount: if there's a token in localStorage, validate it with the backend.
  // This populates the `user` object so ProtectedRoute can correctly allow access.
  // If the token is expired/invalid, fetchUser will clear it and redirect to /login.
  useEffect(() => {
    fetchUser();
  }, [fetchUser]);
  return (
    <BrowserRouter>
      <Routes>
        <Route path="/test" element={<UniverTest />} />
        <Route path="/bench" element={<BenchPage />} />
        <Route path="/bench-windowed" element={<WindowedBenchPage />} />
        {/* A supplier's upload page. Public on purpose: no ProtectedRoute, no frame. */}
        <Route path="/u/:token" element={<UploadLinkPage />} />
        <Route path="/login" element={<LoginPage />} />
        <Route path="/register" element={<RegisterPage />} />
        
        {/* Projects: the home screen, then one project */}
        <Route
          path="/"
          element={
            <ProtectedRoute>
              <Layout>
                <ProjectsPage />
              </Layout>
            </ProtectedRoute>
          }
        />
        <Route
          path="/projects/:projectId"
          element={
            <ProtectedRoute>
              <Layout>
                <ProjectPage />
              </Layout>
            </ProtectedRoute>
          }
        />

        {/* Sheet Route */}
        <Route 
          path="/projects/:projectId/sheets/:sheetId" 
          element={
            <ProtectedRoute>
              <Layout>
                <SheetPage />
              </Layout>
            </ProtectedRoute>
          } 
        />
        {/* Workflows: send a file to a workflow and watch it land */}
        {['/workflows', '/workflows/:workflowId'].map((path) => (
          <Route
            key={path}
            path={path}
            element={
              <ProtectedRoute>
                <Layout>
                  <WithAssistant>
                    <WorkflowsPage />
                  </WithAssistant>
                </Layout>
              </ProtectedRoute>
            }
          />
        ))}
        {/* Reconciliations: two sheets compared by a key. */}
        <Route
          path="/workflows/reconciliations"
          element={
            <ProtectedRoute>
              <Layout>
                <ReconciliationsPage />
              </Layout>
            </ProtectedRoute>
          }
        />
        <Route
          path="/workflows/reconciliations/:recId"
          element={
            <ProtectedRoute>
              <Layout>
                <ReconciliationPage />
              </Layout>
            </ProtectedRoute>
          }
        />
        {/* A new workflow, set up by describing it. Its own conversation, so
            no assistant panel beside it. */}
        <Route
          path="/workflows/new"
          element={
            <ProtectedRoute>
              <Layout>
                <BuilderPage />
              </Layout>
            </ProtectedRoute>
          }
        />
        {/* Everything the workflows did. Declared as its own route so "activity"
            is never read as a workflow id. */}
        <Route
          path="/workflows/activity"
          element={
            <ProtectedRoute>
              <Layout>
                <WithAssistant>
                  <ActivityPage />
                </WithAssistant>
              </Layout>
            </ProtectedRoute>
          }
        />
        {/* One file that came into a workflow: its rows, and what was held and why */}
        <Route
          path="/workflows/:workflowId/runs/:runId"
          element={
            <ProtectedRoute>
              <Layout>
                <WithAssistant>
                  <RunPage />
                </WithAssistant>
              </Layout>
            </ProtectedRoute>
          }
        />
        {/* Settings Route */}
        <Route
          path="/settings"
          element={
            <ProtectedRoute>
              <Layout>
                <SettingsPage />
              </Layout>
            </ProtectedRoute>
          }
        />
      </Routes>
    </BrowserRouter>
  );
}

export default App;
