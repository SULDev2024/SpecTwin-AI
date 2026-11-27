import {useState} from 'react';
import {Link, useNavigate} from 'react-router-dom';
import {useMutation, useQueryClient} from '@tanstack/react-query';
import {ApiError, post, type Model} from '../api/client';
import {useBundle, usePreferences} from '../state';
import {Modal, Notice} from './ui';

export function InvestigationDialog({open, onOpenChange}: {open: boolean; onOpenChange: (v: boolean) => void}) {
  const {t, workspace, setWorkspace, language, setDocumentId} = usePreferences(); const query = useBundle();
  const [selected, setSelected] = useState(''), [mode, setMode] = useState('document_only');
  const [consent, setConsent] = useState(false), [budget, setBudget] = useState(1);
  const navigate = useNavigate(), client = useQueryClient();
  const mutation = useMutation({mutationFn: async () => {
    if (workspace !== 'local' || !selected || mode === 'live') throw new ApiError('stage11_live_disabled');
    setDocumentId(selected);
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
      {workspace !== 'local' ? <><Notice>{t('chooseLocal')}</Notice><button type="button" className="button secondary" onClick={() => {setWorkspace('local'); setSelected('');}}>{t('local')}</button><button type="button" className="button secondary" onClick={() => {setWorkspace('synthetic'); onOpenChange(false); navigate('/');}}>{t('synthetic')}</button></> : <label className="form-field">{t('selectDocument')}<select required value={selected} onChange={e => setSelected(e.target.value)}><option value="">—</option>{query.data?.documents?.map(d => <option value={d.document_id} key={d.document_id}>{d.original_filename}</option>)}</select></label>}
      <label className="form-field">{t('safeMode')}<select value={mode} onChange={e => setMode(e.target.value)}><option value="document_only">{t('documentOnly')}</option><option value="cache_only">{t('cacheOnly')}</option><option value="existing">{t('existing')}</option><option value="integrated">{language === 'ru' ? '?????? ??????-??????? ?? ????' : 'Full offline process from cache'}</option><option value="integrated_document">{language === 'ru' ? '???????? ? ????? ??? ??' : 'Document ? report without AI'}</option><option value="live">{t('livePlan')}</option></select></label>
      <button type="button" className="button secondary" onClick={() => setMode('integrated')}>{language === 'ru' ? 'Полный офлайн-процесс из кэша' : 'Full offline process from cache'}</button>
      <button type="button" className="button secondary" onClick={() => setMode('integrated_document')}>{language === 'ru' ? 'Документ → отчёт без ИИ' : 'Document → report without AI'}</button>
      {mode.startsWith('integrated') && <Notice>{language === 'ru' ? 'Неполные фазы останутся неполными. Живые запросы: 0. Будут созданы пять форматов отчёта.' : 'Incomplete phases remain incomplete. Live requests: 0. Five report formats will be generated.'}</Notice>}
      {mode === 'live' && <><Notice tone="warning">{t('liveBlocked')}</Notice><label className="checkbox-field"><input type="checkbox" checked={consent} onChange={e => setConsent(e.target.checked)}/>{t('liveConsent')}</label><label className="form-field">{t('budget')}<input type="number" min="1" max="3" required value={budget} onChange={e => setBudget(Number(e.target.value))}/></label></>}
      {mutation.isError && <p role="alert" className="feedback error">{t('operationFailed')} {mutation.error instanceof ApiError && <code>{mutation.error.code}</code>}</p>}
      <div className="form-actions"><button type="button" className="button secondary" onClick={() => onOpenChange(false)}>{t('cancel')}</button><button type="submit" className="button primary" disabled={workspace !== 'local' || !selected || mode === 'live' || mutation.isPending}>{mutation.isPending ? t('loading') : t('execute')}</button></div>
    </form>
  </Modal>;
}
