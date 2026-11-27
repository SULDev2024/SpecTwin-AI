import {createContext, useContext, useEffect, useState, type ReactNode} from 'react';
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
  t: (key: MessageKey) => string;
} | null>(null);

export function Preferences({children}: {children: ReactNode}) {
  const [language, setLanguage] = useState<Language>(() => preference('spectwin-language', ['ru', 'en'], 'ru'));
  const [theme, setTheme] = useState<Theme>(() => preference('spectwin-theme', ['light', 'dark', 'system'], 'system'));
  const [demoCase, setDemoCase] = useState<'simulation' | 'investigation' | 'numerical'>(()=>preference('spectwin-demo-case',['simulation','investigation','numerical'],'simulation'));
  useEffect(()=>{try{localStorage.setItem('spectwin-demo-case',demoCase);}catch{/* Optional presentation preference. */}},[demoCase]);
  const [workspace, changeWorkspace] = useState<WorkspaceKey>(() => preference('spectwin-workspace', ['synthetic', 'local'], 'synthetic'));
  const [documentId, setDocumentId] = useState(() => {
    try {const value = localStorage.getItem('spectwin-document') || ''; return /^doc_[a-f0-9]{32}$/.test(value) ? value : '';} catch {return '';}
  });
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
  const setWorkspace = (value: WorkspaceKey) => {
    changeWorkspace(value); setDocumentId('');
    try {localStorage.setItem('spectwin-workspace', value);} catch { /* Storage optional. */ }
  };
  return <Context.Provider value={{language, setLanguage, theme, setTheme, workspace, setWorkspace,
    documentId, setDocumentId, demoCase, setDemoCase, t: key => messages[language][key]}}>{children}</Context.Provider>;
}
export function usePreferences() {
  const value = useContext(Context); if (!value) throw new Error('Missing preferences provider'); return value;
}
export function useBundle() {
  const {workspace, documentId, demoCase} = usePreferences();
  return useQuery({queryKey: ['workspace', workspace, documentId, demoCase], queryFn: ({signal}) => workspace === 'synthetic' && demoCase !== 'simulation' ? request<Bundle>(`/api/v1/studios/demonstrations/${demoCase}`, {signal}) : getBundle(workspace, documentId, signal)});
}
