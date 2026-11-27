import {useEffect, useState} from 'react';
import {Link, useNavigate, useParams} from 'react-router-dom';
import {useMutation, useQuery, useQueryClient} from '@tanstack/react-query';
import {post, request} from '../api/client';
import {terminal, type AnalysisJob, type Capability} from '../api/website';
import {usePreferences} from '../state';
import {Badge, DataTable, ErrorState, KeyValues, Loading, Notice, PageHeader, Panel} from '../components/ui';

function RecoveryControls({job}: {job: AnalysisJob}) {
  const {language} = usePreferences(), ru = language === 'ru', navigate = useNavigate(), client = useQueryClient();
  const [consent, setConsent] = useState(false), [budget, setBudget] = useState(job.recovery?.required_requests || 3);
  const capability = useQuery({queryKey: ['website-capability'], queryFn: () => request<Capability>('/api/v1/website/capabilities')});
  const prepare = useMutation({mutationFn: () => post<AnalysisJob>(`/api/v1/website/analyses/${job.job_id}/recovery`, {}),
    onSuccess: result => {navigate(`/ai-analyses/${result.job_id}`); void client.invalidateQueries({queryKey: ['ai-analyses']});}});
  const resume = useMutation({mutationFn: () => post<AnalysisJob>(`/api/v1/website/analyses/${job.job_id}/resume`, {authorize_live: consent, max_requests: budget}),
    onSuccess: () => {setConsent(false); void client.invalidateQueries({queryKey: ['ai-analyses']});}});
  if (!terminal(job.status) || ['extraction','individual','global'].every(p => job.completed_phases.includes(p))) return null;
  return <Panel title={ru ? 'Восстановление анализа' : 'Analysis recovery'}>
    <Notice>{ru ? 'Подготовка выполняется офлайн и сохраняет исходный анализ. Возобновление требует нового согласия и бюджета. Завершённые фазы и проверенные пакеты не запрашиваются повторно.' : 'Preparation is offline and preserves the original analysis. Resume requires fresh consent and a new budget. Completed phases and validated batches are reused.'}</Notice>
    {job.parent_job_id && <Link className="text-link" to={`/ai-analyses/${job.parent_job_id}`}>{ru ? 'Исходный анализ' : 'Original analysis'}</Link>}
    {job.official_recovery && <Notice>Official checkpoint: {job.recovery?.accepted_requirements} requirements, {job.recovery?.accepted_assessments} accepted assessments, {job.recovery?.potential_findings ?? 38} potential findings. Targets: {job.recovery?.target_aliases?.join(', ')}. Exactly 2 new Flash attempts; estimated {job.recovery?.estimated_total_tokens} tokens, admission reservation {job.recovery?.reserved_total_tokens}. Accepted assessments and findings are retained. Z3/SimPy require validated models/scenarios; Russian reports are generated from retained results.</Notice>}
    {!!job.recovery?.blockers?.length && <Notice tone="warning">{ru ? 'Требуется ручная проверка:' : 'Manual review required:'} {job.recovery.blockers.join(', ')}</Notice>}
    {job.recovery && <KeyValues rows={[
      [ru ? 'Сохранено требований' : 'Preserved requirements', job.recovery.accepted_requirements],
      [ru ? 'Неразрешённые источники' : 'Unresolved source IDs', job.recovery.unresolved_source_ids.join(', ') || '—'],
      [ru ? 'Сохранённые фазы' : 'Reused phases', job.recovery.preserved_phases.join(', ') || '—'],
      [ru ? 'Карантин' : 'Quarantined validation records', job.recovery.quarantine_count],
      [ru ? 'Предыдущие обращения / токены' : 'Historical attempts / tokens', `${job.historical_attempts ?? 0} / ${job.historical_tokens ?? '—'}`],
    ]}/>}
    {job.status !== 'prepared' ? <button className="button secondary" disabled={prepare.isPending} onClick={() => prepare.mutate()}>{ru ? 'Подготовить восстановление офлайн' : 'Prepare recovery offline'}</button>
      : <form className="form-stack" onSubmit={e => {e.preventDefault(); if (consent) resume.mutate();}}>
        <label className="checkbox-field"><input type="checkbox" checked={consent} onChange={e => setConsent(e.target.checked)}/>{ru ? 'Я заново разрешаю отправку нужного контекста в Gemini 2.5 Flash для незавершённых фаз.' : 'I authorize sending relevant context to Gemini 2.5 Flash for the incomplete phases.'}</label>
        <label className="form-field">{ru ? 'Новый бюджет обращений' : 'New provider attempt budget'}<input type="number" min={1} max={30} value={budget} onChange={e => setBudget(Number(e.target.value))}/></label>
        <button className="button primary" disabled={!consent || !!job.recovery?.blockers?.length || !capability.data?.live_enabled || !capability.data.credentials_configured || !Number.isInteger(budget) || budget < 1 || budget > 30 || resume.isPending}>{ru ? 'Возобновить незавершённые фазы' : 'Resume incomplete phases'}</button>
      </form>}
    {(prepare.isError || resume.isError) && <p role="alert">{ru ? 'Восстановление не запущено; сохранённые результаты доступны.' : 'Recovery was not started; saved results remain available.'} {String((prepare.error || resume.error)?.message || '')}</p>}
  </Panel>;
}

export default function LiveAnalyses() {
  const {id} = useParams(), {language, setWorkspace, setDocumentId, setRunId} = usePreferences();
  const ru = language === 'ru', client = useQueryClient();
  const navigate = useNavigate();
  const official = useMutation({mutationFn: () => post<AnalysisJob>('/api/v1/website/official-recovery', {}),
    onSuccess: result => navigate(`/ai-analyses/${result.job_id}`)});
  const query = useQuery({queryKey: ['ai-analyses', id || 'list'],
    queryFn: async () => id ? [await request<AnalysisJob>(`/api/v1/website/analyses/${id}`)] : request<AnalysisJob[]>('/api/v1/website/analyses'),
    refetchInterval: q => q.state.data?.some(j => !terminal(j.status)) ? 1000 : false});
  const job = query.data?.[0];
  useEffect(() => {
    if (!id || !job || !terminal(job.status)) return;
    setWorkspace(job.official_recovery && !job.run_id ? 'latest' : 'local'); setDocumentId(job.document_id); setRunId(job.run_id || '');
    void client.invalidateQueries({queryKey: ['workspace', 'local']});
    void client.invalidateQueries({queryKey: ['local-runs']});
    // Apply each terminal result once; user context changes remain independent afterwards.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [id, job?.status, job?.run_id, client]);
  const cancel = useMutation({mutationFn: () => post(`/api/v1/website/analyses/${id}/cancel`, {}),
    onSuccess: () => client.invalidateQueries({queryKey: ['ai-analyses']})});
  if (query.isPending) return <Loading/>;
  if (query.isError) return <ErrorState retry={() => void query.refetch()}/>;
  if (!id) return <><PageHeader title={ru ? 'Анализы ИИ' : 'AI analyses'}/><Panel><button className="button secondary" disabled={official.isPending} onClick={() => official.mutate()}>Prepare latest official recovery offline</button>{official.isError && <p role="alert">{String(official.error.message)}</p>}<DataTable rows={query.data || []} rowKey={j => j.job_id} columns={[
    {label: 'ID', render: j => <Link to={`/ai-analyses/${j.job_id}`}>{j.job_id}</Link>},
    {label: ru ? 'Статус' : 'Status', render: j => <Badge value={j.status}/>},
    {label: ru ? 'Обращения' : 'Attempts', render: j => `${j.attempts_used} / ${j.budget}`},
  ]}/></Panel></>;
  if (!job) return <Notice>Analysis not found.</Notice>;
  return <><PageHeader title={ru ? 'Анализ ИИ' : 'AI Analysis'} description={job.model || "Gemini 2.5 Flash"} action={<Badge value={job.status}/>}/>
    <RecoveryControls key={job.job_id} job={job}/>
    {job.validation_issues?.map((issue, index) => <Notice key={index} tone="warning">{issue.stage}: {issue.reason}{!!issue.missing?.length && ` · ${ru ? 'Не классифицированы' : 'Unclassified'}: ${issue.missing.join(', ')}`}{!!issue.unexpected?.length && ` · ${ru ? 'Неизвестные ID' : 'Unexpected IDs'}: ${issue.unexpected.join(', ')}`}</Notice>)}
    <Panel title={ru ? 'Ход выполнения' : 'Execution progress'}><div role="status"><KeyValues rows={[
      [ru ? 'Текущая фаза' : 'Current phase', job.phase],
      [ru ? 'Завершённые фазы' : 'Completed phases', job.completed_phases.join(', ') || '—'],
      [ru ? 'Прошло секунд' : 'Elapsed seconds', job.elapsed_seconds.toFixed(1)],
      [ru ? 'Использовано обращений / бюджет' : 'Provider attempts / budget', `${job.attempts_used} / ${job.budget}`],
      [ru ? 'Токены по данным провайдера' : 'Provider reported tokens', job.tokens ?? (ru ? 'Нет данных' : 'Unavailable')],
      [ru ? 'Статус' : 'Status', job.status],
    ]}/></div>{job.error && <p role="alert" className="feedback error">{job.error}</p>}
    {!terminal(job.status) && <button className="button secondary" disabled={cancel.isPending || job.cancel_requested} onClick={() => cancel.mutate()}>{ru ? 'Отменить после текущей фазы' : 'Cancel after current phase'}</button>}
    {job.cancel_requested && <Notice>{ru ? 'Отмена запрошена. Текущий запрос может завершиться и будет учтён.' : 'Cancellation requested. The current request may finish and will count.'}</Notice>}
    {cancel.isError && <p role="alert">{ru ? 'Не удалось запросить отмену.' : 'Cancellation request failed.'}</p>}
    </Panel>
    {!!job.downstream_phases?.length && <Panel title={ru ? 'Фазы обработки' : 'Processing phases'}><DataTable rows={job.downstream_phases} rowKey={p => p.name} columns={[
      {label: ru ? 'Фаза' : 'Phase', render: p => p.name},
      {label: ru ? 'Статус' : 'Status', render: p => <Badge value={p.status}/>},
      {label: ru ? 'Причина' : 'Reason', render: p => p.code || '—'},
    ]}/></Panel>}
    <Notice>{ru ? 'Показаны сохранённые статусы, без искусственного процента готовности. Частичные результаты сохраняются. Z3 и SimPy требуют совместимых моделей и сценариев.' : 'Statuses come from persisted execution, without artificial percentages. Partial results are preserved. Z3 and SimPy require compatible models and scenarios.'}</Notice>
    {job.run_id && <div className="form-actions">{[['/', ru ? 'Обзор' : 'Overview'], ['/findings', ru ? 'Замечания' : 'Findings'], ['/graphs', ru ? 'Граф' : 'Knowledge Graph'], ['/reports', ru ? 'Отчёты' : 'Reports']].map(([path,label]) => <Link className="button secondary" key={path} to={path}>{label}</Link>)}</div>}
    <Link className="text-link" to="/ai-analyses">{ru ? 'История анализов ИИ' : 'AI analysis history'}</Link>
  </>;
}
