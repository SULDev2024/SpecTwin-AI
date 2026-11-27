import {fireEvent, render, screen, waitFor, within} from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import {MemoryRouter, Route, Routes} from 'react-router-dom';
import {QueryClient, QueryClientProvider} from '@tanstack/react-query';
import {vi, describe, it, expect, beforeEach} from 'vitest';
import {Preferences} from '../state';
import {messages} from '../i18n';
import {ApiError, downloadPath, post, request, validateFile, type Bundle} from '../api/client';
import {Badge, CopyText, Coverage, DataTable, Empty, ErrorState, Loading} from '../components/ui';
import {InvestigationDialog} from '../components/workflows';
import Shell from '../components/Shell';
import Findings from '../pages/Findings';
import Investigations from '../pages/Investigations';
import Corrections from '../pages/Corrections';
import {Evidence, Graphs, Simulations, Verifications} from '../pages/Artifacts';
import Reports from '../pages/Reports';
import Settings from '../pages/Settings';
import synthetic from './synthetic.json';
import {syntheticData, view} from '../view';
import type {ReactNode} from 'react';

const fixture = () => structuredClone(synthetic) as Bundle;
function wrap(child: ReactNode, initial = '/') {
  const client = new QueryClient({defaultOptions: {queries: {retry: false}, mutations: {retry: false}}});
  return render(<QueryClientProvider client={client}><Preferences><MemoryRouter initialEntries={[initial]}>{child}</MemoryRouter></Preferences></QueryClientProvider>);
}
beforeEach(() => {
  vi.stubGlobal('fetch', vi.fn(async (input: string) => new Response(JSON.stringify(input.includes('/health') ? {status: 'ok'} : fixture()), {status: 200, headers: {'Content-Type': 'application/json'}})));
});

describe('central client and upload boundaries', () => {
  it.each(['exe', 'html', 'js'])('rejects .%s uploads before transport', extension => {
    expect(validateFile(new File(['test'], `file.${extension}`))).toBe('unsupported_file');
    expect(fetch).not.toHaveBeenCalled();
  });
  it('accepts supported text and rejects empty or oversized files', () => {
    expect(validateFile(new File(['REQ'], 'test.md'))).toBeNull();
    expect(validateFile(new File([], 'test.txt'))).toBe('empty_file');
    expect(validateFile(new File([new Uint8Array(20 * 1024 * 1024 + 1)], 'test.pdf'))).toBe('file_too_large');
  });
  it('retains structured errors and never retries mutation quota failures', async () => {
    vi.mocked(fetch).mockResolvedValue(new Response(JSON.stringify({code: 'quota_exhausted'}), {status: 429}));
    await expect(post('/api/v1/investigations', {mode: 'cache_only'})).rejects.toMatchObject({code: 'quota_exhausted', status: 429});
    expect(fetch).toHaveBeenCalledTimes(1);
  });
  it('classifies network failure without exposing raw exception content', async () => {
    vi.mocked(fetch).mockRejectedValue(new Error('private transport detail'));
    await expect(request('/health')).rejects.toEqual(new ApiError('backend_unavailable'));
  });
  it('passes cancellation through to fetch and releases timers', async () => {
    const controller = new AbortController(); controller.abort();
    await request('/health', {signal: controller.signal});
    const options = vi.mocked(fetch).mock.calls[0][1];
    expect(options?.signal?.aborted).toBe(true);
  });
  it('keeps archive downloads scoped and IDs encoded', () => {
    expect(downloadPath('pilot', '../secret', 'pdf')).toContain('..%2Fsecret');
    expect(downloadPath('local', 'report_id', 'json')).toBe('/api/v1/reports/report_id/download?format=json');
  });
});

describe('reusable states, localization and navigation', () => {
  it('copies original evidence literally without rendering or interpreting it', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, 'clipboard', {configurable: true, value: {writeText}});
    wrap(<CopyText value="Original <script> evidence"/>);
    await userEvent.click(screen.getByRole('button', {name: 'Скопировать цитату'}));
    expect(writeText).toHaveBeenCalledWith('Original <script> evidence');
    expect(await screen.findByText('Скопировано')).toBeVisible();
  });
  it('has the same complete label keys for Russian and English', () => {
    expect(Object.keys(messages.ru).sort()).toEqual(Object.keys(messages.en).sort());
    expect(messages.ru.documents).not.toEqual(messages.en.documents);
  });
  it('renders not-run explicitly instead of success', () => {wrap(<Badge value="not_run"/>); expect(screen.getByText('Не выполнялось')).toBeVisible();});
  it('preserves actual context denominator', () => {wrap(<Coverage supplied={8} total={124}/>); expect(screen.getByRole('progressbar')).toHaveAttribute('aria-valuemax', '124'); expect(screen.getByRole('progressbar')).toHaveAttribute('aria-valuenow', '8');});
  it('does not turn missing coverage into zero or a success bar', () => {wrap(<Coverage/>); expect(screen.queryByRole('progressbar')).not.toBeInTheDocument(); expect(screen.getByText('—')).toBeVisible();});
  it('provides a real loading status', () => {wrap(<Loading/>); expect(screen.getByRole('status')).toHaveTextContent('Загрузка');});
  it('does not imply defect-free when no artifacts exist', () => {wrap(<Empty/>); expect(screen.getByText(/не означает успешную проверку/)).toBeVisible();});
  it('exposes a recoverable error without a mock fallback', async () => {const retry = vi.fn(); wrap(<ErrorState retry={retry}/>); await userEvent.click(screen.getByRole('button', {name: 'Повторить'})); expect(retry).toHaveBeenCalledOnce(); expect(screen.getByRole('alert')).toHaveTextContent('не подменяет реальные данные');});
  it('paginates loaded tables without dropping records', async () => {wrap(<DataTable rows={[1, 2, 3]} pageSize={2} rowKey={r => String(r)} columns={[{label: 'Record', render: r => `record-${r}`}]}/>); expect(screen.queryByText('record-3')).not.toBeInTheDocument(); await userEvent.click(screen.getByRole('button', {name: 'Далее'})); expect(screen.getByText('record-3')).toBeVisible();});
  it('renders every shell navigation link and actual backend status', async () => {wrap(<Routes><Route element={<Shell/>}><Route index element={<div>workspace-content</div>}/></Route></Routes>); expect(screen.getByRole('navigation').querySelectorAll('a')).toHaveLength(10); await waitFor(() => expect(screen.getByText('Сервер подключён')).toBeVisible()); expect(screen.getByRole('link', {name: /Настройки/})).toHaveAttribute('href', '/settings');});
  it('switches and persists language and theme through Settings', async () => {wrap(<Settings/>); await userEvent.selectOptions(screen.getByLabelText('Язык интерфейса'), 'en'); expect(localStorage.getItem('spectwin-language')).toBe('en'); await userEvent.selectOptions(screen.getByLabelText('Appearance'), 'dark'); expect(document.documentElement.dataset.theme).toBe('dark'); expect(localStorage.getItem('spectwin-theme')).toBe('dark');});
});

describe('actual contract-shaped synthetic artifact pages', () => {
  it('labels synthetic formal artifacts even without an analysis or passport', () => {
    const data = fixture(); data.workspace.provenance = 'local_persisted';
    data.analysis = null; data.passports = []; data.corrections = []; data.reports = []; data.simulations = [];
    expect(syntheticData(data)).toBe(true);
  });
  it('keeps retained passport findings visible without an analysis finding register', () => {
    const data = fixture(); data.reports![0].findings = []; data.analysis = null;
    expect(view(data).findings).toHaveLength(1);
    expect(view(data).potentialCount).toBe(1);
  });
  it('filters findings using source data', async () => {const data = fixture(); wrap(<Findings data={data}/>); expect(screen.getAllByRole('row')).toHaveLength(2); await userEvent.type(screen.getByLabelText('Поиск'), 'not-present'); expect(screen.getByText('В этой области нет сохранённых замечаний')).toBeVisible();});
  it('escapes untrusted evidence and never creates scripts', () => {const data = fixture(); const finding = data.reports![0].findings[0].finding; finding.evidence[0].cited_quote = '<script>alert(1)</script>'; const {container} = wrap(<Findings data={data} id={finding.finding_id}/>); expect(screen.getByText('<script>alert(1)</script>')).toBeVisible(); expect(container.querySelector('script')).toBeNull();});
  it('keeps an unknown finding scoped to the current workspace', () => {wrap(<Findings data={fixture()} id="unknown"/>); expect(screen.getByText('Артефакт не найден')).toBeVisible();});
  it('shows unknown investigation as unavailable', () => {wrap(<Investigations data={fixture()} id="unknown"/>); expect(screen.getByText('Артефакт не найден')).toBeVisible();});
  it('renders actual graph summary without inventing node tables', () => {wrap(<Graphs data={fixture()}/>); expect(screen.getByRole('heading', {name: 'Граф знаний'})).toBeVisible(); expect(screen.getByText('Основа прослеживаемости')).toBeVisible();});
  it('renders actual solver result and its scope qualification', () => {const data = fixture(); wrap(<Verifications data={data} id={data.verifications![0].verification_id}/>); expect(screen.getByText('Статус решателя')).toBeVisible(); expect(screen.getAllByText(/SAT относится/).length).toBeGreaterThan(0);});
  it('renders a real simulation timeline rather than fake progress', () => {const data = fixture(); wrap(<Simulations data={data} id={data.simulations![0].simulation_id}/>); expect(screen.getByText('Хронология событий')).toBeVisible(); expect(screen.getByText('Виртуальное время')).toBeVisible(); expect(screen.queryByRole('progressbar')).not.toBeInTheDocument();});
  it('renders passport dimensions and challenger independently', () => {const data = fixture(); wrap(<Evidence data={data} id={data.passports![0].passport_id}/>); expect(screen.getAllByText('Измерения проверки').length).toBeGreaterThan(0); expect(screen.getByText('Итоговое заключение')).toBeVisible(); expect(screen.getByRole('heading', {name: 'Оценка оппонента'})).toBeVisible();});
  it('protects historical correction states from mutation', () => {const data = fixture(); wrap(<Corrections data={data} id={data.corrections![0].correction_id}/>); expect(screen.queryByRole('button', {name: 'Применить редакцию'})).not.toBeInTheDocument(); expect(screen.getByText(/Только чтение/)).toBeVisible();});
  it('requires confirmation before local revision application', async () => {const data = fixture(); data.workspace.read_only = false; data.workspace.key = 'local'; const w = data.corrections![0]; w.revision = null; wrap(<Corrections data={data} id={w.correction_id}/>); await userEvent.click(screen.getByRole('button', {name: 'Применить редакцию'})); expect(screen.getByRole('dialog')).toBeVisible(); expect(fetch).not.toHaveBeenCalled(); await userEvent.click(within(screen.getByRole('dialog')).getByRole('button', {name: 'Отмена'})); expect(screen.queryByRole('dialog')).not.toBeInTheDocument(); expect(fetch).not.toHaveBeenCalled();});
  it('shows actual report listings from the server', async () => {wrap(<Routes><Route path="/reports" element={<Reports/>}/></Routes>, '/reports'); expect(await screen.findByRole('heading', {name: 'Отчёты'})).toBeVisible(); expect(screen.getByText(fixture().reports![0].document.filename)).toBeVisible();});
  it('blocks live execution even after consent and a budget', async () => {localStorage.setItem('spectwin-workspace', 'local'); wrap(<InvestigationDialog open onOpenChange={vi.fn()}/>); await screen.findByText(fixture().documents![0].original_filename); await userEvent.selectOptions(screen.getByLabelText('Выберите локальный документ'), fixture().documents![0].document_id); await userEvent.selectOptions(screen.getByLabelText('Режим по умолчанию'), 'live'); await userEvent.click(screen.getByRole('checkbox')); fireEvent.change(screen.getByLabelText('Максимум обращений к модели'), {target: {value: '2'}}); expect(screen.getByRole('button', {name: 'Запустить офлайн-процесс'})).toBeDisabled(); expect(vi.mocked(fetch).mock.calls.every(([, options]) => !options?.method || options.method === 'GET')).toBe(true);});
});
