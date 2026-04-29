import { Navigate } from 'react-router-dom';
import { useUserStore } from '../stores/userStore';

// 🔧 DEV BYPASS: Set to true to skip auth during Supabase outages/local dev.
// ⚠️ Set back to false before committing or testing auth!
const DEV_BYPASS_AUTH = false;

export const ProtectedRoute = ({ children }: { children: React.ReactNode }) => {
  const user = useUserStore((state) => state.user);
  const isLoading = useUserStore((state) => state.isLoading);

  if (DEV_BYPASS_AUTH) return <>{children}</>;

  // While fetchUser is still in-flight, render nothing to avoid flash-redirect
  if (isLoading) return null;

  // Guard on the validated user object — not just a raw token string.
  // A stale/expired token in localStorage gives a token but no user.
  if (!user) {
    return <Navigate to="/login" replace />;
  }

  return <>{children}</>;
};
