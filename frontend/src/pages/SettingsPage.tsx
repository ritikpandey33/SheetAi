/**
 * SettingsPage.tsx — minimal but real settings page.
 * The top nav has always linked to /settings; until now there was no route,
 * so clicking it rendered a blank page. This gives it an honest destination:
 * account info + sign out, with unbuilt sections clearly labeled.
 */
import { useNavigate } from 'react-router-dom';
import { LogOut, User as UserIcon, CreditCard, Bell } from 'lucide-react';
import { useUserStore } from '../stores/userStore';

export const SettingsPage = () => {
  const { user, logout } = useUserStore();
  const navigate = useNavigate();

  const handleLogout = () => {
    logout();
    navigate('/login');
  };

  return (
    <div className="flex-1 overflow-y-auto bg-white">
      <div className="max-w-xl mx-auto px-6 py-10">
        <h1 className="text-[18px] font-medium text-text-primary mb-6">Settings</h1>

        {/* Account */}
        <section className="mb-6 border border-border rounded-xl overflow-hidden">
          <div className="flex items-center gap-2 px-4 py-2.5 bg-primary border-b border-border">
            <UserIcon size={14} className="text-text-muted" />
            <h2 className="text-[13px] font-medium text-text-primary">Account</h2>
          </div>
          <div className="px-4 py-3 space-y-2.5">
            <div className="flex justify-between items-center">
              <span className="text-[12.5px] text-text-secondary">Name</span>
              <span className="text-[12.5px] text-text-primary font-medium">
                {user?.name || '—'}
              </span>
            </div>
            <div className="flex justify-between items-center">
              <span className="text-[12.5px] text-text-secondary">Email</span>
              <span className="text-[12.5px] text-text-primary font-medium">
                {user?.email || '—'}
              </span>
            </div>
            <div className="flex justify-between items-center">
              <span className="text-[12.5px] text-text-secondary">Plan</span>
              <span className="text-[10px] font-medium bg-accent-green-light text-accent-green-text px-2 py-0.5 rounded-[20px] uppercase tracking-wide">
                {user?.plan || 'free'}
              </span>
            </div>
          </div>
        </section>

        {/* Billing — honest placeholder */}
        <section className="mb-6 border border-border rounded-xl overflow-hidden">
          <div className="flex items-center gap-2 px-4 py-2.5 bg-primary border-b border-border">
            <CreditCard size={14} className="text-text-muted" />
            <h2 className="text-[13px] font-medium text-text-primary">Billing</h2>
          </div>
          <div className="px-4 py-3">
            <p className="text-[12px] text-text-muted">
              Billing and subscription management is coming soon.
            </p>
          </div>
        </section>

        {/* Preferences — honest placeholder */}
        <section className="mb-8 border border-border rounded-xl overflow-hidden">
          <div className="flex items-center gap-2 px-4 py-2.5 bg-primary border-b border-border">
            <Bell size={14} className="text-text-muted" />
            <h2 className="text-[13px] font-medium text-text-primary">Preferences</h2>
          </div>
          <div className="px-4 py-3">
            <p className="text-[12px] text-text-muted">
              Notification and appearance preferences are coming soon.
            </p>
          </div>
        </section>

        {/* Sign out */}
        <button
          onClick={handleLogout}
          className="flex items-center gap-2 px-3.5 py-2 text-[12.5px] font-medium text-red-600 border border-red-200 bg-red-50 hover:bg-red-100 rounded-[7px] transition-colors"
        >
          <LogOut size={13} />
          Sign out
        </button>
      </div>
    </div>
  );
};
