/**
 * The app's left navigation. Same on every page.
 *
 * Only destinations that exist are listed — a link to a screen that is not
 * built yet would be a button that does not work. Collapses to an icon strip
 * (remembered per browser) so the sheet grid can have the width.
 */
import { NavLink, useLocation } from 'react-router-dom';
import { ChevronsLeft, ChevronsRight, FolderClosed, Settings, Workflow } from 'lucide-react';
import { useProjectStore } from '../../stores/projectStore';
import { useUiStore } from '../../stores/uiStore';

export const SideNav = ({ waiting }: { waiting: number }) => {
  const projects = useProjectStore((s) => s.projects);
  const collapsed = useUiStore((s) => s.navCollapsed);
  const toggle = useUiStore((s) => s.toggleNavCollapsed);
  const location = useLocation();

  const onProjects = location.pathname === '/' || location.pathname.startsWith('/projects');
  const items = [
    {
      to: '/',
      label: 'Projects',
      icon: FolderClosed,
      active: onProjects,
      count: projects.length || undefined,
    },
    {
      to: '/workflows',
      label: 'Workflows',
      icon: Workflow,
      active: location.pathname.startsWith('/workflows'),
      count: waiting || undefined,
      countTone: 'alert' as const,
    },
    {
      to: '/settings',
      label: 'Settings',
      icon: Settings,
      active: location.pathname.startsWith('/settings'),
    },
  ];

  return (
    <nav
      className={`shrink-0 bg-nav text-nav-text border-r border-nav-line flex flex-col transition-[width] duration-150 ${
        collapsed ? 'w-[60px]' : 'w-[220px]'
      }`}
    >
      {!collapsed && (
        <div className="px-5 pt-5 pb-2 text-[10.5px] font-semibold tracking-[0.08em] text-nav-muted">
          WORKSPACE
        </div>
      )}
      <div className={`flex flex-col gap-1 ${collapsed ? 'px-2 pt-4' : 'px-3'}`}>
        {items.map((it) => (
          <NavLink
            key={it.label}
            to={it.to}
            title={collapsed ? it.label : undefined}
            className={`flex items-center gap-3 rounded-lg h-10 text-[13px] font-medium transition-colors ${
              collapsed ? 'justify-center' : 'px-3'
            } ${it.active ? 'bg-brand text-white' : 'text-nav-text hover:bg-nav-hover hover:text-white'}`}
          >
            <it.icon size={17} className="shrink-0" />
            {!collapsed && <span className="flex-1">{it.label}</span>}
            {!collapsed && it.count !== undefined && (
              <span
                className={`text-[11px] font-semibold rounded-full px-2 py-0.5 ${
                  it.countTone === 'alert'
                    ? 'bg-accent-amber-bg text-accent-amber-text'
                    : it.active
                      ? 'bg-white/20 text-white'
                      : 'bg-nav-hover text-nav-text'
                }`}
                title={it.countTone === 'alert' ? 'Runs waiting for you' : undefined}
              >
                {it.count}
              </span>
            )}
          </NavLink>
        ))}
      </div>

      <div className="flex-1" />

      <button
        onClick={toggle}
        className={`flex items-center gap-2 m-3 h-9 rounded-lg text-[12px] text-nav-muted hover:text-white hover:bg-nav-hover ${
          collapsed ? 'justify-center' : 'px-3'
        }`}
        title={collapsed ? 'Expand navigation' : 'Collapse navigation'}
      >
        {collapsed ? <ChevronsRight size={16} /> : <ChevronsLeft size={16} />}
        {!collapsed && 'Collapse'}
      </button>
    </nav>
  );
};
