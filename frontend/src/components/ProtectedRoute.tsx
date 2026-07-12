import { Navigate } from 'react-router-dom';
import { useUserStore } from '../stores/userStore';

// 🔧 DEV BYPASS: Set to true to skip auth during Supabase outages/local dev.
// ⚠️ Set back to false before committing or testing auth!
const DEV_BYPASS_AUTH = false;

export const ProtectedRoute = ({ children }: { children: React.ReactNode }) => {
  const user = useUserStore((state) => state.user);
  const isLoading = useUserStore((state) => state.isLoading);
  const token = useUserStore((state) => state.token);
  const authChecked = useUserStore((state) => state.authChecked);

  if (DEV_BYPASS_AUTH) return <>{children}</>;

  // While the token is being validated, render nothing. The first render
  // happens BEFORE App's fetchUser effect even starts (isLoading is still
  // false at that point), so gate on authChecked too — otherwise every hard
  // refresh of a deep link bounces through /login → '/' and the URL is lost.
  if (isLoading || (token && !authChecked)) return null;

  // Guard on the validated user object — not just a raw token string.
  // A stale/expired token in localStorage gives a token but no user.
  if (!user) {
    return <Navigate to="/login" replace />;
  }

  return <>{children}</>;
};
