import React, {Suspense, lazy} from 'react';
import ReactDOM from 'react-dom/client';
import {BrowserRouter, Route, Routes} from 'react-router-dom';
import {QueryClient, QueryClientProvider} from '@tanstack/react-query';
import {Preferences} from './state';
import Shell from './components/Shell';
import {Loading} from './components/ui';
import './styles.css';

const Overview = lazy(() => import('./pages/Overview'));
const Documents = lazy(() => import('./pages/Documents'));
const Explorer = lazy(() => import('./pages/Explorer'));
const Reports = lazy(() => import('./pages/Reports'));
const Settings = lazy(() => import('./pages/Settings'));
const NotFound = lazy(() => import('./pages/NotFound'));
const Executions = lazy(() => import('./pages/Executions'));
const LiveAnalyses = lazy(() => import('./pages/LiveAnalyses'));
const queryClient = new QueryClient({defaultOptions: {
  queries: {retry: false, staleTime: 30000, refetchOnWindowFocus: false}, mutations: {retry: false},
}});
ReactDOM.createRoot(document.getElementById('root')!).render(
  <React.StrictMode><QueryClientProvider client={queryClient}><Preferences><BrowserRouter><Suspense fallback={<Loading/>}><Routes><Route element={<Shell/>}>
    <Route index element={<Overview/>}/><Route path="documents" element={<Documents/>}/><Route path="documents/:id" element={<Documents/>}/>
    <Route path="executions" element={<Executions/>}/><Route path="executions/:id" element={<Executions/>}/>
    <Route path="ai-analyses" element={<LiveAnalyses/>}/><Route path="ai-analyses/:id" element={<LiveAnalyses/>}/>
    {['investigations', 'findings', 'graphs', 'verifications', 'simulations', 'evidence', 'corrections'].map(resource => <React.Fragment key={resource}><Route path={resource} element={<Explorer resource={resource}/>}/><Route path={`${resource}/:id`} element={<Explorer resource={resource}/>}/></React.Fragment>)}
    <Route path="reports" element={<Reports/>}/><Route path="reports/:id" element={<Reports/>}/><Route path="settings" element={<Settings/>}/><Route path="*" element={<NotFound/>}/>
  </Route></Routes></Suspense></BrowserRouter></Preferences></QueryClientProvider></React.StrictMode>,
);
