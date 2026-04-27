import { Navigate } from 'react-router-dom';
import { useUserStore } from '../stores/userStore';

export const ProtectedRoute = ({ children }: { children: React.ReactNode }) => {
  const token = useUserStore((state) => state.token);

  if (!token) {
    return <Navigate to="/login" replace />;
  }

  return <>{children}</>;
};
