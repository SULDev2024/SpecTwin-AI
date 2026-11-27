import {Suspense, useEffect, useState} from 'react';
import {NavLink, Outlet, useLocation} from 'react-router-dom';
import {useQuery} from '@tanstack/react-query';
import {Activity, BookOpenCheck, ChevronRight, CircleHelp, FileCheck2, Files, FlaskConical, GitBranch, LayoutDashboard, Menu, Moon, Network, Plus, Scale, Settings2, ShieldCheck, Sparkles, Sun, X} from 'lucide-react';
import {request, type Model} from '../api/client';
import {useBundle, usePreferences} from '../state';
import {Details, Loading, Notice} from './ui';
import type {MessageKey} from '../i18n';
import {syntheticData} from '../view';
import {useStudio} from '../studios/messages';
import {InvestigationDialog} from './workflows';
import type {LocalRun} from '../api/website';

const navigation: {key: MessageKey; path: string; icon: typeof Files}[] = [
  {key: 'overview', path: '/', icon: LayoutDashboard}, {key: 'documents', path: '/documents', icon: Files},
  {key: 'investigations', path: '/investigations', icon: Scale}, {key: 'findings', path: '/findings', icon: FileCheck2},
  {key: 'graphs', path: '/graphs', icon: Network}, {key: 'verifications', path: '/verifications', icon: ShieldCheck},
  {key: 'simulations', path: '/simulations', icon: FlaskConical}, {key: 'evidence', path: '/evidence', icon: BookOpenCheck},
  {key: 'corrections', path: '/corrections', icon: GitBranch}, {key: 'reports', path: '/reports', icon: Files},
];

function Brand() {
  return <div className="brand"><svg viewBox="0 0 36 40" width="32" height="36" aria-hidden="true"><path d="M4 10 18 2l14 8v18l-14 9L4 29Z" fill="none" stroke="currentColor" strokeWidth="2"/><path d="m4 10 14 8 14-8M18 18v19M4 19l14 8 14-9" fill="none" stroke="currentColor" strokeWidth="2"/></svg><div><strong>SpecTwin <span>AI</span></strong><small>REQUIREMENTS INTELLIGENCE</small></div></div>;
}
export default function Shell() {
  const {t, workspace, setWorkspace, language, setLanguage, theme, setTheme, demoCase, setDemoCase, documentId, setDocumentId, runId, setRunId} = usePreferences();
  const {s}=useStudio();
  const [collapsed, setCollapsed] = useState(false), [mobile, setMobile] = useState(false), [newAnalysis, setNewAnalysis] = useState(false);
  const [compact, setCompact] = useState(() => matchMedia('(max-width: 1000px)').matches);
  useEffect(() => {
    const media = matchMedia('(max-width: 1000px)');
    const update = () => setCompact(media.matches);
    media.addEventListener('change', update);
    return () => media.removeEventListener('change', update);
  }, []);
  const location = useLocation();
  const bundle = useBundle();
  const runs = useQuery({queryKey: ['local-runs'], enabled: workspace === 'local',
    queryFn: () => request<LocalRun[]>('/api/v1/workbench/local-runs'), refetchInterval: 60000});
  const inventory = useQuery({queryKey:['document-inventory'],enabled:workspace==='local',
    queryFn:()=>request<Model<'DocumentSummary'>[]>('/api/v1/documents?limit=100'),staleTime:60000});
  const documentOptions = new Map((inventory.data || bundle.data?.documents || []).map(d=>[d.document_id,{id:d.document_id,name:d.original_filename}]));
  for (const run of runs.data || []) if (!documentOptions.has(run.document_id)) documentOptions.set(run.document_id,{id:run.document_id,name:run.filename});
  useEffect(() => {
    if (workspace !== 'local') return;
    const selected = runs.data?.find(r=>r.run_id===runId);
    if (selected && documentId !== selected.document_id) {setDocumentId(selected.document_id); setRunId(selected.run_id);}
    else if (!documentId && !runId && bundle.data?.document) setDocumentId(bundle.data.document.content.document_id);
  }, [workspace, documentId, runId, runs.data, bundle.data, setDocumentId, setRunId]);
  const isSynthetic = workspace === 'synthetic' || Boolean(bundle.data && syntheticData(bundle.data));
  const page = navigation.find(n => n.path !== '/' && location.pathname.startsWith(n.path))?.key || (location.pathname === '/settings' ? 'settings' : 'overview');
  const health = useQuery({queryKey: ['health'], queryFn: ({signal}) => request<{status: string}>('/health', {signal}, 8000), refetchInterval: 30000});
  const connected = health.isSuccess && health.data.status === 'ok';
  return <div className={`application ${collapsed ? 'sidebar-collapsed' : ''}`}>
    <a className="skip-link" href="#main">{t('skipContent')}</a>
    {mobile && <button className="mobile-scrim" onClick={() => setMobile(false)} aria-label={t('close')}/>}
    <aside id="navigation-sidebar" inert={compact && !mobile} className={`sidebar ${mobile ? 'mobile-open' : ''}`} aria-label={t('workspace')}><Brand/>
      <div className="workspace-label">{t('workspace')}</div>
      <nav>{navigation.map(({key, path, icon: Icon}) => <NavLink key={path} to={path} end={path === '/'} title={collapsed ? t(key) : undefined} onClick={() => setMobile(false)}><Icon size={19}/><span>{t(key)}</span>{key === 'investigations' && <span className="nav-product">SpecCourt</span>}</NavLink>)}</nav>
      <div className="sidebar-bottom"><div className="sidebar-note"><Sparkles size={18}/><div><strong>{t('tagline')}</strong><small>{t('historicalNotice')}</small></div></div><NavLink to="/settings" aria-label={t('settings')} onClick={() => setMobile(false)}><Settings2 size={19}/><span>{t('settings')}</span></NavLink><div className="sidebar-version"><span className="status-dot"/>SpecTwin AI <span>Local website</span></div></div>
    </aside>
    <div className="application-main"><header className="topbar"><div className="topbar-left"><button className="icon-button" aria-label={t('toggleNavigation')} aria-controls="navigation-sidebar" aria-expanded={compact ? mobile : !collapsed} onClick={() => {if (matchMedia('(max-width: 1000px)').matches) setMobile(!mobile); else setCollapsed(!collapsed);}}>{mobile ? <X size={20}/> : <Menu size={20}/>}</button><span className="breadcrumb-root">{t('workspace')}</span><ChevronRight size={13}/><span className="breadcrumb-current">{t(page)}</span></div>
      <div className="topbar-actions"><span className={`connection ${connected ? 'online' : 'offline'}`} role="status"><span className="status-dot"/>{t(health.isPending ? 'connecting' : connected ? 'connected' : 'unavailable')}</span><div className="topbar-divider"/><select className="language-select" aria-label={t('language')} value={language} onChange={e => setLanguage(e.target.value as 'ru' | 'en')}><option value="ru">RU</option><option value="en">EN</option></select><button className="icon-button" aria-label={t('theme')} onClick={() => setTheme(theme === 'dark' ? 'light' : 'dark')}>{theme === 'dark' ? <Sun size={18}/> : <Moon size={18}/>}</button><button className="button primary new-analysis" onClick={() => setNewAnalysis(true)}><Plus size={17}/><span>{t('newAnalysis')}</span></button></div>
    </header>
    <main id="main" tabIndex={-1}><div className="workspace-toolbar"><div className="workspace-selector"><span className="workspace-symbol"><Activity size={16}/></span><label className="sr-only" htmlFor="workspace-select">{t('workspace')}</label><select id="workspace-select" value={workspace} onChange={e => setWorkspace(e.target.value as typeof workspace)}><option value="latest">{language === 'ru' ? 'Последний официальный анализ' : 'Latest official analysis'}</option><option value="pilot">{t('pilot')}</option><option value="synthetic">{t('synthetic')}</option><option value="local">{t('local')}</option></select><span className="workspace-access">{t(workspace === 'local' && !bundle.data?.workspace.read_only ? 'editable' : 'readOnly')}</span></div>{workspace === 'synthetic' && <label className="demo-case-select">{s('demoCase')}<select value={demoCase} onChange={e=>setDemoCase(e.target.value as typeof demoCase)}><option value="simulation">{s('simulationCase')}</option><option value="investigation">{s('investigationCase')}</option><option value="numerical">{s('formalStudio')}</option></select></label>}<span className="workspace-method"><ShieldCheck size={14}/>{bundle.data?.model || 'Gemini 2.5 Flash'}</span></div>
    {workspace === 'local' && <div className="toolbar" style={{flexWrap: 'wrap', gap: 12, marginBottom: 20}}>
      <label className="form-field">{language === 'ru' ? 'Документ' : 'Document'}<select value={documentId} onChange={e => {setDocumentId(e.target.value); setRunId('');}}><option value="">—</option>{[...documentOptions.values()].map(d => <option key={d.id} value={d.id}>{d.name}</option>)}</select></label>
      <label className="form-field">{language === 'ru' ? 'Сохранённый анализ' : 'Historical run'}<select value={runId} onChange={e => {const selected=runs.data?.find(r=>r.run_id===e.target.value); if(selected)setDocumentId(selected.document_id); setRunId(e.target.value);}}><option value="">{language === 'ru' ? 'Последний совместимый' : 'Latest compatible'}</option>{Array.isArray(runs.data) && runs.data.filter(r => !documentId || r.document_id === documentId).map(r => <option key={r.run_id} value={r.run_id}>{r.generated_at.slice(0, 19)} · {r.status} · {r.run_id.slice(-8)}</option>)}</select></label>
      <NavLink className="text-link" to="/ai-analyses">{language === 'ru' ? 'История анализов ИИ' : 'AI analysis history'}</NavLink>
      <span>{bundle.data?.workspace.read_only ? t('readOnly') : t('editable')}</span>
    </div>}
    {isSynthetic ? <Notice tone="synthetic">{t('syntheticNotice')}</Notice> : ['latest', 'pilot'].includes(workspace) ? <Notice tone="warning">{t('partialNotice')}</Notice> : <Notice>{t('uploadSafe')}</Notice>}
    {bundle.data?.limitations?.some(l=>l.startsWith('A local document revision exists.')) && <Notice tone="warning">{language==='ru'?'???? ????? ????????? ????????. ?????????? ??????, ?????????, ???? ? ?????????????? ???????? ??? ????? ????????; ????????????? ???????????? ?? ???????????.':'A local revision exists. Previous analysis, findings, graph and evidence are stale for the revised document; semantic revalidation has not run.'}</Notice>}
    <Suspense fallback={<Loading/>}><Outlet/></Suspense>
    {!!bundle.data?.limitations?.length && <Details label={t('uncertainty')} value={bundle.data.limitations}/>}
    <footer className="app-footer"><span>SpecTwin AI <span className="footer-separator">/</span> {t('platform')}</span><span><CircleHelp size={13}/>{t('sourceVerified')}</span></footer></main></div>
    <InvestigationDialog open={newAnalysis} onOpenChange={setNewAnalysis}/>
  </div>;
}
