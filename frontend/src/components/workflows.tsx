import {useState} from 'react';
import {Link, useNavigate} from 'react-router-dom';
import {useMutation, useQuery, useQueryClient} from '@tanstack/react-query';
import {ApiError, post, request, type Model} from '../api/client';
import type {AnalysisJob, Capability} from '../api/website';
import {useBundle, usePreferences} from '../state';
import {Modal, Notice} from './ui';

export function InvestigationDialog({open, onOpenChange}: {open: boolean; onOpenChange: (v: boolean) => void}) {
  const {t, workspace, setWorkspace, language, setDocumentId} = usePreferences(); const query = useBundle();
  const [selected, setSelected] = useState(''), [mode, setMode] = useState('document_only');
  const [consent, setConsent] = useState(false), [budget, setBudget] = useState(3);
  const [model, setModel] = useState('gemini-2.5-flash');
  const navigate = useNavigate(), client = useQueryClient();
  const capability = useQuery({queryKey: ['website-capability'], enabled: open,
    queryFn: () => request<Capability>('/api/v1/website/capabilities')});
  const [submissionKey, setSubmissionKey] = useState(() => crypto.randomUUID().replaceAll('-', ''));
  const ru = language === 'ru';
  const liveReady = capability.data?.live_enabled && capability.data.credentials_configured;
  const mutation = useMutation({mutationFn: async () => {
    if (workspace !== 'local' || !selected) throw new ApiError('document_required');
    setDocumentId(selected);
    if (mode === 'live') {
      if (!liveReady || !consent || budget < 1 || budget > 30) throw new ApiError('website_live_not_authorized');
      const result = await post<AnalysisJob>('/api/v1/website/analyses', {
        document_id: selected, authorize_live: consent, max_requests: budget, submission_key: submissionKey,
        model,
      });
      setSubmissionKey(crypto.randomUUID().replaceAll('-', '')); setConsent(false);
      navigate(`/ai-analyses/${result.job_id}`); return;
    }
    if (mode === 'existing') {navigate(`/documents/${selected}`); return;}
    if (mode === 'integrated' || mode === 'integrated_document') {
      const result = await post<Model<'IntegrationRun'>>('/api/v1/executions', {document_id: selected, mode: mode === 'integrated' ? 'cache_only' : 'document_only', authorize_live: false, max_requests: 0, formalization: 'cache_only', semantic_review: 'cache_only', formats: ['pdf', 'json', 'html', 'docx', 'md']});
      navigate(`/executions/${result.execution_id}`);
    } else if (mode === 'document_only') {
      const graph = await post<Model<'KnowledgeGraph'>>('/api/v1/graphs', {document_id: selected, mode: 'document_only'});
      navigate(`/graphs/${graph.graph_id}`);
    } else {
      const result = await post<Model<'InvestigationResult'>>('/api/v1/investigations', {document_id: selected, mode: 'cache_only', authorize_live: false, max_requests: 0, output_language: language});
      navigate(`/investigations/${result.investigation_id}`);
    }
    await client.invalidateQueries({queryKey: ['workspace', 'local']});
  }, onSuccess: () => onOpenChange(false)});
  return <Modal open={open} onOpenChange={onOpenChange} title={t('newAnalysis')} description={t('uploadSafe')}>
    <Link className="text-link" to="/executions" onClick={() => onOpenChange(false)}>{t('executions')}</Link>
    <form className="form-stack" onSubmit={e => {e.preventDefault(); mutation.mutate();}}>
      {mode === 'live' && <label className="form-field">{ru ? 'Модель' : 'Model'}<select value={model} onChange={e=>setModel(e.target.value)}><option value="gemini-2.5-flash">Gemini 2.5 Flash (default)</option>{capability.data?.available_models?.includes('gemini-4-hydrogen') && <option value="gemini-4-hydrogen">Gemini 4 Hydrogen (experimental)</option>}</select>{model==='gemini-4-hydrogen' && <small>{ru?'Проверен только короткий JSON-запрос. Полный анализ и восстановление не проверены.':'Only a small JSON request was verified. Full analysis and recovery are unvalidated.'}</small>}</label>}
      {workspace !== 'local' ? <><Notice>{t('chooseLocal')}</Notice><button type="button" className="button secondary" onClick={() => {setWorkspace('local'); setSelected('');}}>{t('local')}</button><button type="button" className="button secondary" onClick={() => {setWorkspace('synthetic'); onOpenChange(false); navigate('/');}}>{t('synthetic')}</button></> : <label className="form-field">{t('selectDocument')}<select required value={selected} onChange={e => setSelected(e.target.value)}><option value="">—</option>{query.data?.documents?.map(d => <option value={d.document_id} key={d.document_id}>{d.original_filename}</option>)}</select></label>}
      <label className="form-field">{t('safeMode')}<select value={mode} onChange={e => setMode(e.target.value)}><option value="document_only">{t('documentOnly')}</option><option value="cache_only">{t('cacheOnly')}</option><option value="existing">{t('existing')}</option><option value="integrated">{language === 'ru' ? '?????? ??????-??????? ?? ????' : 'Full offline process from cache'}</option><option value="integrated_document">{language === 'ru' ? '???????? ? ????? ??? ??' : 'Document ? report without AI'}</option><option value="live">{t('livePlan')}</option></select></label>
      <button type="button" className="button secondary" onClick={() => setMode('integrated')}>{language === 'ru' ? 'Полный офлайн-процесс из кэша' : 'Full offline process from cache'}</button>
      <button type="button" className="button secondary" onClick={() => setMode('integrated_document')}>{language === 'ru' ? 'Документ → отчёт без ИИ' : 'Document → report without AI'}</button>
      {mode.startsWith('integrated') && <Notice>{language === 'ru' ? 'Неполные фазы останутся неполными. Живые запросы: 0. Будут созданы пять форматов отчёта.' : 'Incomplete phases remain incomplete. Live requests: 0. Five report formats will be generated.'}</Notice>}
      {mode === 'live' && <><Notice tone="warning">{liveReady
        ? (ru ? 'Выбранный текст будет отправлен в Gemini 2.5 Flash. Ошибочные запросы учитываются в бюджете; автоматических повторов нет. Для трёх фаз обычно нужно минимум 3 обращения. Отмена действует между фазами.' : 'Relevant source text will be sent to the selected Gemini model. Failed attempts count; no automatic retries. Three phases normally need at least 3 attempts. Cancellation takes effect between phases.')
        : (ru ? 'Живой анализ недоступен в текущем сервере или отсутствует серверный API-ключ. Запустите сервер website_main.' : 'Live analysis is unavailable in this server or the backend API key is missing. Start the website_main server.')}</Notice><label className="checkbox-field"><input type="checkbox" checked={consent} onChange={e => setConsent(e.target.checked)}/>{t('liveConsent')}</label><label className="form-field">{t('budget')}<input type="number" min="1" max="30" required value={budget} onChange={e => setBudget(Number(e.target.value))}/></label></>}
      {mutation.isError && <p role="alert" className="feedback error">{t('operationFailed')} {mutation.error instanceof ApiError && <code>{mutation.error.code}</code>}</p>}
      <div className="form-actions"><button type="button" className="button secondary" onClick={() => onOpenChange(false)}>{t('cancel')}</button><button type="submit" className="button primary" disabled={workspace !== 'local' || !selected || (mode === 'live' && (!liveReady || !consent || !Number.isInteger(budget) || budget < 1 || budget > 30)) || mutation.isPending}>{mutation.isPending ? t('loading') : mode === 'live' && liveReady ? (ru ? 'Начать ИИ-анализ' : 'Start AI Analysis') : t('execute')}</button></div>
    </form>
  </Modal>;
}
