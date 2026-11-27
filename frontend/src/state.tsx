import {createContext, useCallback, useContext, useEffect, useState, type ReactNode} from 'react';
import {useQuery} from '@tanstack/react-query';
import {getBundle, request, type Bundle, type WorkspaceKey} from './api/client';
import {messages, type MessageKey} from './i18n';

type Language = 'ru' | 'en';
type Theme = 'light' | 'dark' | 'system';
function preference<T extends string>(key: string, allowed: readonly T[], fallback: T): T {
  try { const value = localStorage.getItem(key) as T; return allowed.includes(value) ? value : fallback; }
  catch { return fallback; }
}
const Context = createContext<{
  language: Language; setLanguage: (value: Language) => void;
  theme: Theme; setTheme: (value: Theme) => void;
  workspace: WorkspaceKey; setWorkspace: (value: WorkspaceKey) => void;
  demoCase: 'simulation' | 'investigation' | 'numerical'; setDemoCase: (value: 'simulation' | 'investigation' | 'numerical') => void;
  documentId: string; setDocumentId: (value: string) => void;
  runId: string; setRunId: (value: string) => void;
  t: (key: MessageKey) => string;
} | null>(null);

export function Preferences({children}: {children: ReactNode}) {
  const [language, setLanguage] = useState<Language>(() => preference('spectwin-language', ['ru', 'en'], 'ru'));
  const [theme, setTheme] = useState<Theme>(() => preference('spectwin-theme', ['light', 'dark', 'system'], 'system'));
  const [demoCase, setDemoCase] = useState<'simulation' | 'investigation' | 'numerical'>(()=>preference('spectwin-demo-case',['simulation','investigation','numerical'],'simulation'));
  useEffect(()=>{try{localStorage.setItem('spectwin-demo-case',demoCase);}catch{/* Optional presentation preference. */}},[demoCase]);
  const [selection, setSelection] = useState(() => {
    const workspace = preference<WorkspaceKey>('spectwin-workspace', ['latest','pilot','synthetic','local'], 'synthetic');
    try {const run = localStorage.getItem('spectwin-run') || '', document = localStorage.getItem('spectwin-document') || '';
      return {workspace, runId: /^report_[a-f0-9]{32}$/.test(run) ? run : '', documentId: /^doc_[a-f0-9]{32}$/.test(document) ? document : ''};
    } catch {return {workspace,runId:'',documentId:''};}
  });
  const {workspace,runId,documentId} = selection;
  const setRunId = useCallback((value: string) => setSelection(previous => previous.runId === value ? previous : {...previous,runId:value}), []);
  useEffect(() => {try {localStorage.setItem('spectwin-run', runId);} catch { /* Storage optional. */ }}, [runId]);
  const setDocumentId = useCallback((value: string) => setSelection(previous => previous.documentId === value ? previous : {...previous,documentId:value,runId:''}), []);
  useEffect(() => {try {localStorage.setItem('spectwin-document', documentId);} catch { /* Storage optional. */ }}, [documentId]);
  useEffect(() => {
    document.documentElement.lang = language;
    try {localStorage.setItem('spectwin-language', language);} catch { /* Storage optional. */ }
  }, [language]);
  useEffect(() => {
    const media = matchMedia('(prefers-color-scheme: dark)');
    const apply = () => {document.documentElement.dataset.theme = theme === 'system' ? (media.matches ? 'dark' : 'light') : theme;};
    apply(); media.addEventListener('change', apply);
    try {localStorage.setItem('spectwin-theme', theme);} catch { /* Storage optional. */ }
    return () => media.removeEventListener('change', apply);
  }, [theme]);
  const setWorkspace = useCallback((value: WorkspaceKey) => {
    setSelection(previous => previous.workspace === value ? previous : {workspace:value,documentId:'',runId:''});
    try {localStorage.setItem('spectwin-workspace', value);} catch { /* Storage optional. */ }
  }, []);
  return <Context.Provider value={{language, setLanguage, theme, setTheme, workspace, setWorkspace,
    documentId, setDocumentId, runId, setRunId, demoCase, setDemoCase, t: key => messages[language][key]}}>{children}</Context.Provider>;
}
export function usePreferences() {
  const value = useContext(Context); if (!value) throw new Error('Missing preferences provider'); return value;
}
export function useBundle() {
  const {workspace, documentId, demoCase, runId} = usePreferences();
  return useQuery({queryKey: ['workspace', workspace, documentId, demoCase, runId], queryFn: ({signal}) => workspace === 'synthetic' && demoCase !== 'simulation' ? request<Bundle>(`/api/v1/studios/demonstrations/${demoCase}`, {signal}) : getBundle(workspace, documentId, signal, runId)});
}
