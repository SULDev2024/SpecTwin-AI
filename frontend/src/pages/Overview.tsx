import {lazy, Suspense} from 'react';
import {Link} from 'react-router-dom';
import {ArrowUpRight, BookOpenCheck, CircleHelp, FileCheck2, FileText, ListChecks, RefreshCw, ShieldCheck, Workflow} from 'lucide-react';
import {useBundle, usePreferences} from '../state';
import {Badge, Coverage, DataTable, Empty, ErrorState, Loading, Metric, PageHeader, Panel, TextLink} from '../components/ui';
import {bytes, date, view} from '../view';
import {ApiError} from '../api/client';
import {eventSummary, translatedStatus} from '../i18n';

const Distribution = lazy(() => import('../components/Distribution'));
export default function Overview() {
  const query = useBundle(); const {t, language} = usePreferences();
  if (query.isPending) return <Loading/>;
  if (query.isError) return <ErrorState retry={() => void query.refetch()} code={query.error instanceof ApiError ? query.error.code : undefined}/>;
  const data = query.data, v = view(data), parsed = data.document;
  const counts: Record<string, number> = {}; v.findings.filter(f => !data.passports?.some(p => p.finding_id === f.finding_id && p.decision.status === 'rejected_unsupported_claim')).forEach(f => {counts[f.category] = (counts[f.category] || 0) + 1;});
  const activity = data.investigations?.[0]?.events?.slice(-4).reverse() || [];
  return <>
    <PageHeader eyebrow="REQUIREMENTS INTELLIGENCE" title={t('welcome')} description={t('overviewDescription')} action={<button className="button secondary" onClick={() => void query.refetch()} disabled={query.isFetching}><RefreshCw size={15}/>{t('refresh')}</button>}/>
    <div className="metrics-grid"><Metric label={t('requirements')} value={v.requirementCount} icon={<ListChecks size={17}/>} hint={parsed?.metadata.original_filename}/><Metric label={t('assessments')} value={v.assessedCount} icon={<FileCheck2 size={17}/>} hint={v.assessedCount != null && v.requirementCount ? `${v.assessedCount}/${v.requirementCount} (${(100*v.assessedCount/v.requirementCount).toFixed(2)}%)` : undefined}/><Metric label={t('potential')} value={v.potentialCount} icon={<ShieldCheck size={17}/>} hint={t('sourceVerified')}/><Metric label={t('clarifications')} value={v.clarificationCount} icon={<CircleHelp size={17}/>} hint={t('humanReview')}/></div>
    <div className="dashboard-grid"><div className="stack">
      <Panel title={t('sourceDocument')} action={parsed && <TextLink to={`/documents/${parsed.content.document_id}`}>{t('detail')}</TextLink>}>{parsed ? <><div className="document-summary"><div className="document-symbol"><FileText size={25}/></div><div><h3>{parsed.metadata.original_filename}</h3><Badge value={v.analysis?.status || v.report?.metadata.analysis_status || parsed.content.status}/><small>{bytes(parsed.metadata.file_size)} <span aria-hidden="true">·</span> {parsed.content.file_format.toUpperCase()} <span aria-hidden="true">·</span> {date(parsed.metadata.processed_at, language)}</small></div></div><dl className="source-meta"><div><dt>{t('sections')}</dt><dd>{parsed.content.sections.length}</dd></div><div><dt>{t('blocks')}</dt><dd>{parsed.content.blocks.length}</dd></div><div><dt>{t('provenance')}</dt><dd>{translatedStatus(data.workspace.provenance, language)}</dd></div></dl></> : <Empty/>}</Panel>
      <Panel className="flush" title={t('recentFindings')} action={<TextLink to="/findings">{t('viewAll')}</TextLink>}><DataTable rows={v.findings.slice(0, 4)} rowKey={f => f.finding_id} columns={[
        {label: t('category'), render: f => <Link className="finding-name" to={`/findings/${f.finding_id}`}>{translatedStatus(f.category, language)}<small>{f.requirement_ids.map(id => id.length > 20 ? `${id.slice(0, 17)}…` : id).join(', ')}</small></Link>},
        {label: t('severity'), render: f => <Badge value={f.severity}/>},
        {label: t('status'), render: f => <Badge value={data.passports?.find(p => p.finding_id === f.finding_id)?.decision.status || 'verification_incomplete'}/>},
        {label: t('actions'), render: f => <Link aria-label={`${t('detail')} ${f.finding_id}`} to={`/findings/${f.finding_id}`} className="icon-button"><ArrowUpRight size={16}/></Link>},
      ]}/></Panel>
      <Panel title={t('recentActivity')} action={<TextLink to="/investigations">SpecCourt</TextLink>}>{activity.length ? <div className="activity-list">{activity.map(e => <div className="activity-item" key={e.event_id}><span className="activity-marker"/><div><p>{eventSummary(e.summary, language)}</p><small>{e.node} · {date(e.timestamp, language)}</small></div></div>)}</div> : <Empty/>}</Panel>
    </div><div className="stack">
      <Panel title={t('coverage')}><Coverage supplied={v.coverage?.supplied_source_blocks ?? v.analysis?.coverage?.extraction_source_block_ids?.length} total={v.coverage?.total_source_blocks ?? parsed?.content.blocks.length}/></Panel>
      <Panel title={t('potential')}>{v.findings.length ? <><Suspense fallback={<Loading/>}><Distribution counts={counts}/></Suspense><p className="chart-note">{t('retained')}: {v.potentialCount}. {t('sourceVerified')}</p></> : <Empty title={t('noFindings')} description={t('noFindingsDescription')}/>}</Panel>
      <Panel title={t('verificationOverview')}><div className="method-row"><span><Workflow size={16}/>LangGraph</span><Badge value={data.investigations?.[0]?.status || 'not_run'}/></div><div className="method-row"><span><ShieldCheck size={16}/>Z3</span><Badge value={data.verifications?.[0]?.solver_status || 'not_run'}/></div><div className="method-row"><span><Workflow size={16}/>SimPy</span><Badge value={data.simulations?.[0]?.status || 'not_run'}/></div><div className="method-row"><span><BookOpenCheck size={16}/>{t('evidence')}</span><span>{data.passports?.length ?? '—'}</span></div><div className="method-row"><span>{t('documents')}</span><span>{data.documents?.length ?? '—'}</span></div><div className="method-row"><span>{t('reports')}</span><span>{data.reports?.length ?? '—'}</span></div></Panel>
      <Panel title={t('methods')}><div className="method-row"><span>{t('investigations')}</span><span>{data.investigations?.length ?? '—'}</span></div><div className="method-row"><span>{t('corrections')}</span><span>{data.corrections?.length ?? '—'}</span></div><div className="method-row"><span>{t('supportedCount')}</span><span>{v.report?.summary.supported_findings ?? '—'}</span></div><div className="method-row"><span>{t('rejected')}</span><span>{v.report?.summary.rejected_findings ?? '—'}</span></div><div className="method-row"><span>{t('historicalRejected')}</span><span>{v.report?.summary.historical_rejections ?? '—'}</span></div><div className="method-row"><span>{t('approvedCount')}</span><span>{v.report?.summary.approved_corrections ?? data.corrections?.filter(w => w.approval).length ?? '—'}</span></div><div className="method-row"><span>{t('appliedCount')}</span><span>{v.report?.summary.applied_corrections ?? data.corrections?.filter(w => w.revision).length ?? '—'}</span></div></Panel>
    </div></div>
  </>;
}
