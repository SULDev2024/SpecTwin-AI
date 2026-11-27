import {render, screen} from '@testing-library/react';
import {MemoryRouter, Route, Routes} from 'react-router-dom';
import {QueryClient, QueryClientProvider} from '@tanstack/react-query';
import {vi, it, expect} from 'vitest';
import {Preferences} from '../state';
import Executions from '../pages/Executions';

it('shows a backend disconnection without substituting synthetic results', async () => {
  localStorage.setItem('spectwin-language', 'en');
  vi.stubGlobal('fetch', vi.fn(async () => {throw new Error('SYNTHETIC disconnection');}));
  render(<QueryClientProvider client={new QueryClient({defaultOptions: {queries: {retry: false}}})}><Preferences><MemoryRouter><Executions/></MemoryRouter></Preferences></QueryClientProvider>);
  expect(await screen.findByText('Execution could not be loaded.')).toBeVisible();
  expect(screen.queryByText('Synthetic fixture data')).not.toBeInTheDocument();
});

it('shows persisted partial phases without claiming semantic completeness', async () => {
  localStorage.setItem('spectwin-language', 'en');
  vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({execution_id: 'execution_test', status: 'partial', provenance: 'synthetic_fixture', request: {document_id: 'doc_test'}, phases: [{name: 'simulation', status: 'blocked', seconds: 0.1, artifact_ids: [], code: 'unresolved_conflict'}], coverage: {}, errors: []}), {status: 200})));
  render(<QueryClientProvider client={new QueryClient({defaultOptions: {queries: {retry: false}}})}><Preferences><MemoryRouter initialEntries={['/executions/execution_test']}><Routes><Route path="/executions/:id" element={<Executions/>}/></Routes></MemoryRouter></Preferences></QueryClientProvider>);
  expect(await screen.findByText('Complete semantic verification is not established.', {exact: false})).toBeVisible();
  expect(screen.getByText('unresolved_conflict')).toBeVisible();
  expect(screen.getByText('Synthetic fixture data')).toBeVisible();
  expect(screen.queryByRole('button', {name: 'Resume offline'})).not.toBeInTheDocument();
});
