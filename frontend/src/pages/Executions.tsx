import {Link, useParams} from 'react-router-dom';
import {useMutation, useQuery, useQueryClient} from '@tanstack/react-query';
import {post, request, type Model} from '../api/client';
import {usePreferences} from '../state';
import {Badge, DataTable, Details, Loading, Notice, PageHeader, Panel} from '../components/ui';

type Run = Model<'IntegrationRun'>;
const routes: Record<string, string> = {graph: 'graphs', verification: 'verifications', simulation: 'simulations', evidence: 'evidence', corrections: 'corrections', report: 'reports', investigation_consolidation: 'investigations'};
export default function Executions() {
  const {id} = useParams(), {language, workspace, documentId, setDocumentId, setWorkspace} = usePreferences();
  const ru = language === 'ru', client = useQueryClient();
  const query = useQuery({queryKey: ['executions', id || 'list'], queryFn: async ({signal}) => id ? [await request<Run>(`/api/v1/executions/${encodeURIComponent(id)}`, {signal})] : request<Run[]>('/api/v1/executions', {signal})});
  const run = query.data?.find(r => r.execution_id === id);
  const resume = useMutation({mutationFn: () => post<Run>('/api/v1/executions', {...run!.request, resume_id: id, authorize_live: false, max_requests: 0}), onSuccess: async () => {await client.invalidateQueries({queryKey: ['executions']}); await client.invalidateQueries({queryKey: ['workspace', 'local']});}});
  const title = ru ? 'Сквозное выполнение' : 'End-to-end execution';
  if (query.isPending) return <Loading/>;
  if (query.isError) return <Notice tone="warning">{ru ? 'Не удалось загрузить выполнение.' : 'Execution could not be loaded.'}</Notice>;
  if (!id) return <><PageHeader title={title} description={ru ? 'Сохранённые офлайн-процессы' : 'Persisted offline processes'}/><Panel><DataTable rows={query.data || []} rowKey={r => r.execution_id} columns={[{label: 'ID', render: r => <Link to={`/executions/${r.execution_id}`}>{r.execution_id}</Link>}, {label: ru ? 'Статус' : 'Status', render: r => <Badge value={r.status || 'unknown'}/>}]}/></Panel></>;
  if (!run) return <Notice>{ru ? 'Выполнение не найдено.' : 'Execution not found.'}</Notice>;
  const selected = workspace === 'local' && documentId === run.request.document_id;
  return <><PageHeader title={title} description={run.execution_id} action={<Badge value={run.status || 'unknown'}/>}/>
    <Notice tone="warning">{ru ? 'Живые запросы: 0. Полная семантическая проверка не подтверждена. Успешное создание отчёта не означает готовность требований.' : 'Live requests: 0. Complete semantic verification is not established. Report generation does not establish requirements readiness.'}</Notice>
    {run.provenance === 'synthetic_fixture' && <Notice tone="synthetic">{ru ? 'Синтетические тестовые данные' : 'Synthetic fixture data'}</Notice>}
    {!selected && <button className="button secondary" onClick={() => {setWorkspace('local'); setDocumentId(run.request.document_id);}}>{ru ? 'Открыть контекст документа' : 'Open document context'}</button>}
    <Panel title={ru ? 'Фазы' : 'Phases'}><DataTable rows={run.phases || []} rowKey={p => p.name} columns={[{label: ru ? 'Фаза' : 'Phase', render: p => p.name}, {label: ru ? 'Статус' : 'Status', render: p => <Badge value={p.status || 'unknown'}/>}, {label: ru ? 'Секунды' : 'Seconds', render: p => p.seconds?.toFixed(3)}, {label: ru ? 'Артефакты / причина' : 'Artifacts / reason', render: p => <>{p.code}<div>{p.artifact_ids?.map(a => routes[p.name] && selected ? <Link className="text-link" key={a} to={`/${routes[p.name]}/${a}`}>{a} </Link> : <code key={a}>{a} </code>)}</div></>}]}/></Panel>
    {run.provenance !== 'synthetic_fixture' && selected && <button className="button secondary" disabled={resume.isPending} onClick={() => resume.mutate()}>{ru ? 'Возобновить офлайн' : 'Resume offline'}</button>}
    {resume.isError && <p role="alert">{ru ? 'Возобновление не выполнено; сохранённые результаты доступны.' : 'Resume failed; persisted results remain available.'}</p>}
    <Panel><Details label={ru ? 'Покрытие и ограничения' : 'Coverage and limitations'} value={run.coverage}/><Details label={ru ? 'Ошибки' : 'Errors'} value={run.errors}/></Panel>
  </>;
}
