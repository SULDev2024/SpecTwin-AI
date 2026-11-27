import {useState, type ReactNode} from 'react';
import {Link} from 'react-router-dom';
import * as Dialog from '@radix-ui/react-dialog';
import {AlertCircle, ArrowRight, Check, ChevronLeft, ChevronRight, Copy, FileSearch, RefreshCw, X} from 'lucide-react';
import {usePreferences} from '../state';
import {translatedStatus} from '../i18n';

export function PageHeader({title, description, action, eyebrow}: {title: string; description?: string; action?: ReactNode; eyebrow?: string}) {
  return <header className="page-heading"><div>{eyebrow && <p className="eyebrow">{eyebrow}</p>}<h1>{title}</h1>{description && <p className="subtitle">{description}</p>}</div><div className="heading-actions">{action}</div></header>;
}
export function Panel({title, children, action, className = ''}: {title?: string; children: ReactNode; action?: ReactNode; className?: string}) {
  return <section className={`panel ${className}`}>{title && <div className="panel-heading"><h2>{title}</h2>{action}</div>}<div className="panel-body">{children}</div></section>;
}
export function Badge({value, tone}: {value: string; tone?: string}) {
  const {language} = usePreferences();
  const kind = tone || (/failed|critical|rejected|unsat/.test(value) ? 'danger' : /partial|incomplete|clarification|medium|not_run|insufficient/.test(value) ? 'warning' : /completed|approved|sat|complete/.test(value) ? 'success' : 'neutral');
  return <span className={`badge ${kind}`}><span aria-hidden="true" className="status-dot"/>{translatedStatus(value, language)}</span>;
}
export function Empty({title, description}: {title?: string; description?: string}) {
  const {t} = usePreferences();
  return <div className="empty-state"><span className="empty-icon"><FileSearch size={26}/></span><h3>{title || t('noData')}</h3><p>{description || t('noDataDescription')}</p></div>;
}
export function Loading() {
  const {t} = usePreferences();
  return <div role="status" aria-live="polite" className="loading-state"><span className="spinner"/>{t('loading')}<div className="skeleton-row"/><div className="skeleton-row"/></div>;
}
export function ErrorState({retry, code}: {retry?: () => void; code?: string}) {
  const {t} = usePreferences();
  return <div className="error-state" role="alert"><AlertCircle size={24}/><h2>{t('error')}</h2><p>{t('backendHelp')}</p>{code && <code>{code}</code>}{retry && <button className="button secondary" onClick={retry}><RefreshCw size={16}/>{t('retry')}</button>}</div>;
}
export function Metric({label, value, icon, hint}: {label: string; value: number | null | undefined; icon: ReactNode; hint?: string}) {
  const {t} = usePreferences();
  return <div className="metric-card"><div className="metric-top"><span>{label}</span><span className="metric-icon">{icon}</span></div><strong className={value == null ? 'metric-unavailable' : ''}>{value ?? '—'}</strong><small>{hint || (value == null ? t('unavailableValue') : '')}</small></div>;
}
export function Coverage({supplied, total}: {supplied?: number; total?: number}) {
  const {t} = usePreferences();
  return <div className="coverage"><div className="coverage-value"><strong>{supplied == null || total == null ? '—' : `${supplied} / ${total}`}</strong><span>{t('blocks')}</span></div>{supplied != null && total != null && total > 0 && <><div className="coverage-track" role="progressbar" aria-label={t('sourceCoverage')} aria-valuenow={supplied} aria-valuemin={0} aria-valuemax={total}><span style={{width: `${Math.min(100, supplied / total * 100)}%`}}/></div><p>{t('contextNotProof')}</p></>}</div>;
}
export function CopyId({value}: {value: string}) {
  const {t} = usePreferences(); const [copied, setCopied] = useState(false);
  return <span className="identifier"><code>{value}</code><button className="icon-button" aria-label={copied ? t('copied') : t('copy')} onClick={() => {void navigator.clipboard?.writeText(value).then(() => setCopied(true));}}>{copied ? <Check size={14}/> : <Copy size={14}/>}</button></span>;
}
export function CopyText({value}: {value: string}) {
  const {t} = usePreferences(); const [state, setState] = useState<'ready' | 'copied' | 'error'>('ready');
  return <button className="text-link" onClick={() => {
    if (!navigator.clipboard) {setState('error'); return;}
    void navigator.clipboard.writeText(value).then(() => setState('copied')).catch(() => setState('error'));
  }}>{state === 'copied' ? <Check size={14}/> : <Copy size={14}/>}{t(state === 'copied' ? 'copied' : state === 'error' ? 'operationFailed' : 'copyEvidence')}</button>;
}
export function DataTable<T>({rows, columns, rowKey, pageSize = 15, caption}: {
  rows: T[]; columns: {label: string; render: (row: T) => ReactNode}[];
  rowKey: (row: T, index: number) => string; pageSize?: number; caption?: string;
}) {
  const {t} = usePreferences(); const [page, setPage] = useState(0);
  const max = Math.max(0, Math.ceil(rows.length / pageSize) - 1), current = Math.min(page, max);
  if (!rows.length) return <Empty/>;
  return <div className="table-container"><div className="table-scroll"><table><caption className="sr-only">{caption || columns.map(c => c.label).join(', ')}</caption><thead><tr>{columns.map(c => <th scope="col" key={c.label}>{c.label}</th>)}</tr></thead><tbody>{rows.slice(current * pageSize, (current + 1) * pageSize).map((row, i) => <tr key={rowKey(row, i)}>{columns.map(c => <td key={c.label}>{c.render(row)}</td>)}</tr>)}</tbody></table></div><div className="table-footer"><span>{rows.length} {t('records')}</span><div><button className="icon-button" disabled={current === 0} aria-label={t('previous')} onClick={() => setPage(current - 1)}><ChevronLeft size={16}/></button><span>{t('page')} {current + 1} / {max + 1}</span><button className="icon-button" disabled={current >= max} aria-label={t('next')} onClick={() => setPage(current + 1)}><ChevronRight size={16}/></button></div></div></div>;
}
export function Details({label, value, open = false}: {label: string; value: unknown; open?: boolean}) {
  return <details className="structured-details" open={open || undefined}><summary>{label}</summary><pre>{JSON.stringify(value ?? null, null, 2)}</pre></details>;
}
export function KeyValues({rows}: {rows: [string, ReactNode][]}) {
  return <dl className="key-values">{rows.map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{value ?? '—'}</dd></div>)}</dl>;
}
export function Modal({open, onOpenChange, title, description, children}: {open: boolean; onOpenChange: (v: boolean) => void; title: string; description: string; children: ReactNode}) {
  const {t} = usePreferences();
  return <Dialog.Root open={open} onOpenChange={onOpenChange}><Dialog.Portal><Dialog.Overlay className="dialog-overlay"/><Dialog.Content className="dialog-content"><Dialog.Title>{title}</Dialog.Title><Dialog.Description>{description}</Dialog.Description><Dialog.Close className="dialog-close icon-button" aria-label={t('close')}><X size={20}/></Dialog.Close>{children}</Dialog.Content></Dialog.Portal></Dialog.Root>;
}
export function TextLink({to, children}: {to: string; children: ReactNode}) {
  return <Link className="text-link" to={to}>{children}<ArrowRight size={15}/></Link>;
}
export function Notice({children, tone = 'info'}: {children: ReactNode; tone?: 'info' | 'warning' | 'synthetic'}) {
  return <div className={`notice ${tone}`}><AlertCircle size={17} aria-hidden="true"/><span>{children}</span></div>;
}
