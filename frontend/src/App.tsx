import { BrowserRouter, Routes, Route, Navigate } from 'react-router-dom';
import { LoginPage } from './pages/LoginPage';
import { RegisterPage } from './pages/RegisterPage';
import { SheetPage } from './pages/SheetPage';
import { ProtectedRoute } from './components/ProtectedRoute';
import { Layout } from './components/Layout';
import UniverTest from './pages/UniverTest';

function App() {
  return (
    <BrowserRouter>
      <Routes>
        <Route path="/test" element={<UniverTest />} />
        <Route path="/login" element={<LoginPage />} />
        <Route path="/register" element={<RegisterPage />} />
        
        {/* Dashboard Route */}
        <Route 
          path="/" 
          element={
            <ProtectedRoute>
              <Layout>
                <div className="h-full w-full flex flex-col items-center justify-center text-text-secondary">
                  <h1 className="text-2xl font-medium text-text-primary mb-2">Welcome to SheetAI</h1>
                  <p>Select a project or create a new one from the sidebar.</p>
                </div>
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
      </Routes>
    </BrowserRouter>
  );
}

export default App;
