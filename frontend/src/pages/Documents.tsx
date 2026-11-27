import {useEffect, useRef, useState} from 'react';
import {Link, useParams,useSearchParams} from 'react-router-dom';
import {useMutation, useQuery, useQueryClient} from '@tanstack/react-query';
import {FileUp, Search, UploadCloud} from 'lucide-react';
import {ApiError, request, upload, validateFile, type Model} from '../api/client';
import {useBundle, usePreferences} from '../state';
import {Badge, CopyId, DataTable, Details, Empty, ErrorState, KeyValues, Loading, PageHeader, Panel, TextLink} from '../components/ui';
import {bytes, date, view} from '../view';

export default function Documents() {
  const {id} = useParams(); const {t, workspace, setWorkspace, documentId, setDocumentId, language} = usePreferences();
  const query = useBundle(), client = useQueryClient(), fileInput = useRef<HTMLInputElement>(null);
  const [blockPage, setBlockPage] = useState(0);
  const [searchParams] = useSearchParams();
  useEffect(() => setBlockPage(0), [id]);
  const [search, setSearch] = useState(''), [error, setError] = useState(''), [dragging, setDragging] = useState(false), [page, setPage] = useState(0);
  const docQuery = useQuery({queryKey: ['document', id], enabled: workspace === 'local' && !!id, queryFn: ({signal}) => request<Model<'ParsedDocument'>>(`/api/v1/documents/${encodeURIComponent(id!)}`, {signal})});
  useEffect(()=>{const parsed=workspace==='local'?docQuery.data:query.data?.document;const target=searchParams.get('block');if(!target||!parsed||parsed.content.document_id!==id)return;const index=parsed.content.blocks.findIndex(b=>b.block_id===target);if(index>=0){setBlockPage(Math.floor(index/20));const timer=setTimeout(()=>document.getElementById(target)?.scrollIntoView({block:'center'}),100);return()=>clearTimeout(timer);}},[searchParams,docQuery.data,query.data,workspace,id]);
  const localList = useQuery({queryKey: ['documents', page], enabled: workspace === 'local' && !id, queryFn: ({signal}) => request<Model<'DocumentSummary'>[]>(`/api/v1/documents?offset=${page * 20}&limit=20`, {signal})});
  const mutation = useMutation({mutationFn: (file: File) => upload(file), onSuccess: result => {
    setDocumentId(result.document.content.document_id); setError('');
    void client.invalidateQueries({queryKey: ['workspace', 'local']}); void client.invalidateQueries({queryKey: ['documents']});
  }});
  const choose = (file?: File) => {if (!file) return; const issue = validateFile(file); if (issue) setError(issue); else {setError(''); mutation.mutate(file);}};
  if (query.isPending) return <Loading/>;
  if (query.isError || docQuery.isError || localList.isError) return <ErrorState retry={() => {void query.refetch(); if (id) void docQuery.refetch(); else if (workspace === 'local') void localList.refetch();}}/>;
  const data = query.data;
  if (id) {
    if (workspace === 'local' && docQuery.isPending) return <Loading/>;
    const parsed = workspace === 'local' ? docQuery.data : data.document;
    if (!parsed || parsed.content.document_id !== id) return <Empty title={t('notFound')} description={t('notFoundDescription')}/>;
    const v = view(data);
    return <><PageHeader eyebrow={t('documents')} title={parsed.metadata.original_filename} description={t('previewLimitation')} action={workspace === 'local' && documentId !== id ? <button className="button secondary" onClick={() => setDocumentId(id)}>{t('open')}</button> : <Badge value={parsed.content.status}/>}/>
      <div className="two-columns"><div className="stack"><Panel title={t('sourcePreview')}>{parsed.content.blocks.slice(blockPage * 20, (blockPage + 1) * 20).map(b => <div className="source-block" id={b.block_id} key={b.block_id}><CopyId value={b.block_id}/><p>{b.original_text}</p><Details label={t('location')} value={b.source}/></div>)}{parsed.content.blocks.length > 20 && <div className="form-actions"><button className="button secondary" disabled={blockPage === 0} onClick={() => setBlockPage(blockPage - 1)}>{t('previous')}</button><span>{t('page')} {blockPage + 1} / {Math.ceil(parsed.content.blocks.length / 20)}</span><button className="button secondary" disabled={(blockPage + 1) * 20 >= parsed.content.blocks.length} onClick={() => setBlockPage(blockPage + 1)}>{t('next')}</button></div>}</Panel><Panel title={t('requirements')}>{v.requirements.length && data.document?.content.document_id === id ? <DataTable rows={v.requirements} rowKey={r => r.requirement_id} columns={[{label: t('identifier'), render: r => <code>{r.original_identifier || r.requirement_id}</code>}, {label: t('original'), render: r => r.original_text}, {label: t('status'), render: r => <Details label={t('assessments')} value={r.assessment}/>}]}/> : <Empty/>}</Panel></div>
      <div className="stack"><Panel title={t('detail')}><KeyValues rows={[[t('identifier'), <CopyId value={id}/>], [t('fingerprint'), <code>{parsed.content.fingerprint}</code>], [t('size'), bytes(parsed.metadata.file_size)], [t('updated'), date(parsed.metadata.processed_at, language)], [t('sections'), parsed.content.sections.length], [t('blocks'), parsed.content.blocks.length], [t('tables'), parsed.content.tables.length], [t('candidates'), parsed.content.requirements.length]]}/></Panel><Panel title={t('sections')}><Details label={t('sections')} value={parsed.content.sections}/><Details label={t('tables')} value={parsed.content.tables}/><Details label={t('candidates')} value={parsed.content.requirements}/><Details label={t('documentVersions')} value={data.corrections?.filter(w => w.request.document_id === id && w.revision).map(w => w.revision) || []}/></Panel><Panel title={t('actions')}><div className="form-stack"><TextLink to="/investigations">{t('investigations')}</TextLink><TextLink to="/findings">{t('findings')}</TextLink><TextLink to="/reports">{t('reports')}</TextLink></div></Panel></div></div>
    </>;
  }
  const documents = (workspace === 'local' ? localList.data : data.documents) || [];
  return <><PageHeader title={t('documents')} description={t('uploadSafe')} action={<button className="button primary" onClick={() => workspace === 'local' ? fileInput.current?.click() : setWorkspace('local')}><FileUp size={16}/>{t('upload')}</button>}/>
    {workspace === 'local' && <Panel><div className={`upload-zone ${dragging ? 'dragging' : ''}`} onDragOver={e => {e.preventDefault(); setDragging(true);}} onDragLeave={() => setDragging(false)} onDrop={e => {e.preventDefault(); setDragging(false); if (!mutation.isPending) choose(e.dataTransfer.files[0]);}}><UploadCloud size={30}/><p>{mutation.isPending ? t('uploading') : t('dropFile')}</p><small>{t('uploadDescription')}</small><button className="button secondary" disabled={mutation.isPending} onClick={() => fileInput.current?.click()}>{t('chooseFile')}</button></div><p className="upload-help">{t('uploadSafe')}</p></Panel>}
    <input className="sr-only" type="file" ref={fileInput} accept=".pdf,.docx,.md,.markdown,.txt" aria-label={t('chooseFile')} onChange={e => {choose(e.target.files?.[0]); e.target.value = '';}}/>
    {error && <p className="feedback error" role="alert">{t(error as 'unsupported_file')}</p>}{mutation.isError && <p className="feedback error" role="alert">{t('operationFailed')} {mutation.error instanceof ApiError && mutation.error.code}</p>}{mutation.isSuccess && <p className="feedback" role="status">{t('operationComplete')} <Link className="text-link" to={`/documents/${mutation.data.document.content.document_id}`}>{t('open')}</Link></p>}
    <div className="toolbar" style={{marginTop: 22}}><div className="search-field"><Search size={15}/><input aria-label={t('search')} placeholder={t('search')} value={search} onChange={e => setSearch(e.target.value)}/></div></div>
    <Panel className="flush"><DataTable rows={documents.filter(d => d.original_filename.toLocaleLowerCase().includes(search.toLocaleLowerCase()))} rowKey={d => d.document_id} columns={[{label: t('filename'), render: d => <Link className="finding-name" to={`/documents/${d.document_id}`} onClick={() => workspace === 'local' && setDocumentId(d.document_id)}>{d.original_filename}<small>{d.document_id}</small></Link>}, {label: t('format'), render: d => d.file_format.toUpperCase()}, {label: t('size'), render: d => bytes(d.file_size)}, {label: t('status'), render: d => <Badge value={d.status}/>}, {label: t('actions'), render: d => <TextLink to={`/documents/${d.document_id}`}>{t('open')}</TextLink>}]}/></Panel>
    {workspace === 'local' && <div className="form-actions"><button className="button secondary" disabled={page === 0} onClick={() => setPage(page - 1)}>{t('previous')}</button><span>{t('page')} {page + 1}</span><button className="button secondary" disabled={documents.length < 20} onClick={() => setPage(page + 1)}>{t('next')}</button></div>}
  </>;
}
