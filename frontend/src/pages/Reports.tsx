import {useEffect, useState} from 'react';
import {useNavigate, useParams} from 'react-router-dom';
import {useMutation, useQueryClient} from '@tanstack/react-query';
import {Download, FilePlus2, FileText} from 'lucide-react';
import {apiBase, download, post, type Format, type Model} from '../api/client';
import {useBundle, usePreferences} from '../state';
import {Badge, CopyId, DataTable, Details, Empty, ErrorState, KeyValues, Loading, Modal, Notice, PageHeader, Panel, TextLink} from '../components/ui';
import {bytes, date, syntheticData} from '../view';

const formats: Format[] = ['pdf', 'json', 'html', 'docx', 'md'];
export default function Reports() {
  const {t, workspace, language, setWorkspace, setRunId, setDocumentId} = usePreferences(), query = useBundle(), {id} = useParams();
  const [generating, setGenerating] = useState(false), [selected, setSelected] = useState<Format[]>(formats), [previewOpen, setPreviewOpen] = useState(false), [previewPage, setPreviewPage] = useState(1);
  const client = useQueryClient(), navigate = useNavigate();
  useEffect(() => {setPreviewOpen(false);}, [workspace, id]);
  const variant = useMutation({mutationFn: ({source, profile}: {source: string; profile: 'executive' | 'full_technical'}) => post<{report_id: string; document_id: string}>(`/api/v1/reports/${source}/variant`, {profile}),
    onSuccess: async result => {setWorkspace('local'); setDocumentId(result.document_id); setRunId(result.report_id); await client.invalidateQueries({queryKey:['workspace','local']}); navigate(`/reports/${result.report_id}`);}});

  const downloading = useMutation({mutationFn: ({format, preview}: {format: Format; preview: boolean}) => download(workspace, id!, format, preview)});
  const generation = useMutation({mutationFn: async () => {
    const data = query.data;
    if (!data?.document || data.workspace.read_only || !selected.length) throw new Error('Invalid report context');
    const request: Model<'ReportRequest'> = {document_id: data.document.content.document_id,
      document_fingerprint: data.document.content.fingerprint, analysis_id: data.analysis?.analysis_id,
      graph_id: data.graph?.graph_id, verification_ids: data.verifications?.map(v => v.verification_id),
      simulation_ids: data.simulations?.map(s => s.simulation_id), evidence_run_ids: [...new Set(data.passports?.map(p => p.run_id))], correction_ids: data.corrections?.map(w => w.correction_id),
      configuration: {formats: selected, language: 'ru', synthetic_demo: syntheticData(data)},
    };
    return post<Model<'ReportGenerationResult'>>('/api/v1/reports', request);
  }, onSuccess: async result => {await client.invalidateQueries({queryKey: ['workspace', 'local']}); setGenerating(false); navigate(`/reports/${result.report.metadata.report_id}`);}});
  if (query.isPending) return <Loading/>;
  if (query.isError) return <ErrorState retry={() => void query.refetch()}/>;
  const data = query.data, report = data.reports?.find(r => r.metadata.report_id === id), manifest = data.manifests?.find(m => m.report_id === id);
  if (id && !report) return <Empty title={t('notFound')} description={t('notFoundDescription')}/>;
  return <><PageHeader title={t('reports')} description={t('reportDescription')} action={<button className="button primary" disabled={data.workspace.read_only || !data.document} onClick={() => setGenerating(true)}><FilePlus2 size={16}/>{t('generateReport')}</button>}/>
    {(report || data.reports?.[0]) && <Panel title="Варианты отчёта">
      <Notice>Оба варианта генерируются из сохранённых артефактов без новых запросов к Gemini. Исторические отчёты сохраняются.</Notice>
      <div className="form-actions">{(['executive','full_technical'] as const).map(profile => {
        const source = report || data.reports?.[0]; if (!source) return null;
        const available = data.reports?.find(r => (r.configuration?.profile || 'full_technical') === profile), current = !!available;
        const label = profile === 'executive' ? 'Executive Report — краткий отчёт для жюри' : 'Full Technical Report — полные технические доказательства';
        return <button key={profile} className="button secondary" disabled={variant.isPending || downloading.isPending} onClick={() => available ? download(workspace, available.metadata.report_id, 'pdf', false) : variant.mutate({source:source.metadata.report_id,profile})}>{variant.isPending ? 'Формирование…' : current ? label + ' · PDF' : 'Сформировать ' + label}</button>;
      })}</div>{variant.isError && <p role="alert">{String(variant.error.message)}</p>}
    </Panel>}
    {report && !!report.issue_groups?.length && <Panel title="Консолидированные проблемы">
      <Notice>Темы для решения не являются независимо подтверждёнными дефектами. Исходные оценки и паспорта сохранены; редакционное ревью показано отдельно.</Notice>
      <KeyValues rows={[["Темы для решения", report.issue_groups.length], ["Исходные наблюдения", report.findings.length], ["Ошибочные cURL-наблюдения", report.findings.filter(f => f.review_status === 'false_positive_curl_get').length], ["Неполные пояснения", report.findings.filter(f => f.review_status === 'incomplete_explanation').length]]}/>
      <DataTable rows={report.issue_groups} rowKey={g => g.group_id} columns={[{label:'Проблема',render:g=>g.title},{label:'Классификация',render:g=>g.classification},{label:'Наблюдения',render:g=>g.finding_ids.length},{label:'Предлагаемое уточнение',render:g=>g.proposed_correction}]}/>
    </Panel>}
    {!id ? <Panel className="flush"><DataTable rows={data.reports || []} rowKey={r => r.metadata.report_id} columns={[{label: t('identifier'), render: r => <TextLink to={`/reports/${r.metadata.report_id}`}>{r.document.filename}<small><code>{r.metadata.report_id}</code></small></TextLink>}, {label: t('updated'), render: r => date(r.metadata.generated_at, language)}, {label: t('status'), render: r => <Badge value={r.metadata.analysis_status}/>}, {label: t('provenance'), render: r => r.metadata.synthetic ? t('synthetic') : data.workspace.provenance}]}/></Panel> : report && <div className="stack"><Panel title={report.document.filename}><CopyId value={id}/><KeyValues rows={[[t('status'), <Badge value={report.metadata.analysis_status}/>], [t('updated'), date(report.metadata.generated_at, language)], [t('fingerprint'), <code>{report.metadata.document_fingerprint}</code>], [t('requirements'), report.summary.requirement_count], ['Исходные наблюдения', report.summary.potential_findings]]}/></Panel><Panel title={t('reportFormats')}><div className="report-formats">{formats.map(format => {const artifact = manifest?.output_files.find(a => a.format === format); return <div className="format-card" key={format}><FileText size={19}/><div><strong>{format.toUpperCase()}</strong><small style={{display: 'block', color: 'var(--muted)'}}>{artifact ? bytes(artifact.bytes) : t('unavailableValue')}</small></div><button className="icon-button" disabled={!artifact || downloading.isPending} aria-label={`${t('download')} ${format.toUpperCase()}`} onClick={() => downloading.mutate({format, preview: false})}><Download size={17}/></button></div>;})}</div><div className="form-actions"><button className="button secondary" disabled={!manifest?.output_files.some(a => a.format === 'pdf') || downloading.isPending} onClick={() => {setPreviewOpen(true); setPreviewPage(1);}}>{t('preview')}</button></div>{downloading.isError && <p role="alert" className="feedback error">{t('operationFailed')}</p>}{previewOpen && <div><img className="report-page-preview" alt={`${t('preview')} · ${previewPage}`} src={apiBase + `/api/v1/workbench/workspaces/${workspace}/reports/${encodeURIComponent(id!)}/preview?page=${previewPage}`}/><div className="form-actions"><button className="button secondary" disabled={previewPage <= 1} onClick={() => setPreviewPage(previewPage - 1)}>{t('previous')}</button><span>{t('page')} {previewPage} / {manifest?.metrics.pdf_pages || '—'}</span><button className="button secondary" disabled={previewPage >= (manifest?.metrics.pdf_pages || 1)} onClick={() => setPreviewPage(previewPage + 1)}>{t('next')}</button></div></div>}</Panel><Panel title={t('coverage')}><Details label={t('coverage')} value={report.coverage}/><Details label={t('uncertainty')} value={report.limitations}/></Panel><Panel title={t('manifest')}><Details label={t('manifest')} value={manifest}/><Details label={t('detail')} value={report.summary}/></Panel></div>}
    <Modal open={generating} onOpenChange={setGenerating} title={t('generateReport')} description={t('reportDescription')}><form className="form-stack" onSubmit={e => {e.preventDefault(); generation.mutate();}}><label className="form-field">{t('reportLanguage')}<select value="ru" disabled><option value="ru">Русский</option></select></label><p className="upload-help">{t('russianOnly')}</p><fieldset><legend>{t('reportFormats')}</legend><div className="report-formats">{formats.map(f => <label className="checkbox-field" key={f}><input type="checkbox" checked={selected.includes(f)} onChange={e => setSelected(e.target.checked ? [...selected, f] : selected.filter(x => x !== f))}/>{f.toUpperCase()}</label>)}</div></fieldset><Notice>{t('reportDescription')}</Notice>{generation.isError && <p role="alert" className="feedback error">{t('operationFailed')}</p>}<div className="form-actions"><button type="button" className="button secondary" onClick={() => setGenerating(false)}>{t('cancel')}</button><button className="button primary" disabled={!selected.length || generation.isPending}>{generation.isPending ? t('loading') : t('generateReport')}</button></div></form></Modal>
  </>;
}
