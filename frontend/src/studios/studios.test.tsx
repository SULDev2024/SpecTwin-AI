import {act,render,renderHook,screen} from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import {QueryClient,QueryClientProvider} from '@tanstack/react-query';
import {MemoryRouter} from 'react-router-dom';
import {describe,it,expect,vi,afterEach} from 'vitest';
import type {ReactNode} from 'react';
import {Preferences} from '../state';
import type {Bundle,Model} from '../api/client';
import {parseExactJson} from '../api/client';
import synthetic from '../test/synthetic.json';
import graphJson from '../../../docs/artifacts/stage-05/synthetic-impact.graph.json';
import GraphStudio,{filterGraph} from './GraphStudio';
import {layoutGraph} from './layout';
import SimulationStudio,{recordedState,usePlayback,exactValue} from './SimulationStudio';
import FormalStudio,{atomicInterval,expressionText} from './FormalStudio';
import EvidenceStudio,{evidenceDimensions} from './EvidenceStudio';
import FlowStudio,{RevisionDiff} from './FlowStudio';
import CourtStudio from './CourtStudio';
import {StudioFrame} from './shared';
const bundle=()=>structuredClone(synthetic) as Bundle;
const graph=graphJson as Model<'KnowledgeGraph'>;
function wrap(child:ReactNode){return render(<QueryClientProvider client={new QueryClient({defaultOptions:{queries:{retry:false}}})}><Preferences><MemoryRouter>{child}</MemoryRouter></Preferences></QueryClientProvider>);}
afterEach(()=>{vi.useRealTimers();vi.unstubAllGlobals();});

describe('exact backend values',()=>{
 it('preserves arbitrarily large integer tokens without changing source quotations',()=>{const x=parseExactJson('{"amount":900719925474099312345,"negative":-900719925474099312345,"quote":"900719925474099312345 and \\"quoted\\"","small":100,"ratio":"1/3","metric":0.25}') as Record<string,unknown>;expect(x.amount).toBe('900719925474099312345');expect(x.negative).toBe('-900719925474099312345');expect(x.quote).toBe('900719925474099312345 and "quoted"');expect(x.small).toBe(100);expect(x.metric).toBe(.25);expect(x.ratio).toBe('1/3');});
 it('keeps exact rational strings and missing values visible',()=>{expect(exactValue('3/10')).toBe('3/10');expect(exactValue(null)).toBe('—');});
});
describe('actual graph mapping and presentation',()=>{
 const all={search:'',type:'',relation:'',verification:'',origin:''};
 it('does not request a graph when the local document context is empty',()=>{localStorage.setItem('spectwin-workspace','local');vi.stubGlobal('fetch',vi.fn());const data=bundle();data.document=null;data.graph=null;wrap(<GraphStudio data={data}/>);expect(screen.getByText(/Нет совместимого артефакта/)).toBeVisible();expect(fetch).not.toHaveBeenCalled();});
 it('preserves all actual identifiers, directions and provenance',()=>{const result=filterGraph(graph,all);expect(result.nodes).toEqual(graph.nodes);expect(result.edges).toEqual(graph.edges);});
 it('filters relationships without inventing replacement edges',()=>{const relation=graph.edges[0].type;expect(filterGraph(graph,{...all,relation}).edges.every(e=>e.type===relation)).toBe(true);});
 it('filters nodes and removes dangling edges',()=>{const result=filterGraph(graph,{...all,type:graph.nodes[0].type});const ids=new Set(result.nodes.map(n=>n.node_id));expect(result.edges.every(e=>ids.has(e.source)&&ids.has(e.target))).toBe(true);});
 it('searches real original labels and returns an honest empty result',()=>{expect(filterGraph(graph,{...all,search:'not-an-actual-node-xyz'})).toEqual({nodes:[],edges:[]});const n=graph.nodes[0];expect(filterGraph(graph,{...all,search:n.node_id}).nodes.map(n=>n.node_id)).toEqual([n.node_id]);});
 it('limits the view to actual selected-node neighbors',()=>{const n=graph.nodes[0].node_id;const result=filterGraph(graph,{...all,neighbor:n});expect(result.nodes.every(x=>x.node_id===n||graph.edges.some(e=>(e.source===n&&e.target===x.node_id)||(e.target===n&&e.source===x.node_id)))).toBe(true);});
 it('produces stable finite layout coordinates without mutating evidence',()=>{const before=JSON.stringify(graph);const input={nodes:graph.nodes.map(n=>({id:n.node_id})),edges:graph.edges};const a=layoutGraph(input),b=layoutGraph(input);expect(a.positions).toEqual(b.positions);expect(Object.keys(a.positions)).toHaveLength(graph.nodes.length);expect(Object.values(a.positions).every(p=>Number.isFinite(p.x)&&Number.isFinite(p.y))).toBe(true);expect(JSON.stringify(graph)).toBe(before);});
});
describe('recorded timeline semantics',()=>{
 it('reconstructs final state from committed deltas only',()=>{const sim=bundle().simulations![0];expect(recordedState(sim,sim.timeline.entries.length)).toEqual(Object.fromEntries(Object.entries(sim.final_state.variables||{}).map(([k,v])=>[k,v.value])));});
 it('does not commit proposals from an unresolved conflict',()=>{const sim=bundle().simulations![0];const index=sim.timeline.entries.findIndex(e=>e.conflicts.length);expect(index).toBeGreaterThanOrEqual(0);const event=sim.timeline.entries[index];const before=recordedState(sim,index),after=recordedState(sim,index+1);for(const p of event.proposals.filter(p=>!event.committed.some(c=>c.variable_key===p.variable_key)))expect(after[p.variable_key]).toEqual(before[p.variable_key]);});
 it('pauses, resumes, advances and cleans up playback timers',()=>{vi.useFakeTimers();const {result,unmount}=renderHook(()=>usePlayback(3));act(()=>result.current.setPlaying(true));act(()=>vi.advanceTimersByTime(1000));expect(result.current.cursor).toBe(1);act(()=>result.current.setPlaying(false));act(()=>vi.advanceTimersByTime(3000));expect(result.current.cursor).toBe(1);act(()=>result.current.setPlaying(true));act(()=>vi.advanceTimersByTime(1000));expect(result.current.cursor).toBe(2);unmount();expect(vi.getTimerCount()).toBe(0);});
 it('shows unavailable artifacts without synthesizing scenarios',()=>{const data=bundle();data.simulations=[];wrap(<SimulationStudio data={data}/>);expect(screen.getByText(/Нет совместимого артефакта/)).toBeVisible();});
 it('highlights each policy actual changed values independently',async()=>{const data=bundle();wrap(<SimulationStudio data={data}/>);await userEvent.click(screen.getByRole('button',{name:'Синхронное сравнение политик'}));await userEvent.click(screen.getByRole('button',{name:'Перейти к первому расхождению'}));const comparison=data.corrections![0].revalidation!.simulation!;for(const [label,sim] of [['Исходный вариант',comparison.original],['Альтернативный вариант',comparison.alternative]] as const){const panel=screen.getByRole('heading',{name:label}).closest('.panel')!;const current=recordedState(sim,comparison.first_divergence!),previous=recordedState(sim,comparison.first_divergence!-1);expect(panel.querySelectorAll('.state-value.changed')).toHaveLength(Object.keys(current).filter(k=>current[k]!==previous[k]).length);}});
 it('jumps to actual conflict and synchronizes recorded policy comparison',async()=>{const data=bundle();wrap(<SimulationStudio data={data}/>);await userEvent.click(screen.getByRole('button',{name:'Перейти к конфликту'}));const sim=data.simulations![0];expect(screen.getByTestId('playback-position')).toHaveTextContent(String(sim.timeline.entries.findIndex(e=>e.conflicts.length)+1)+' /');await userEvent.click(screen.getByRole('button',{name:'Синхронное сравнение политик'}));expect(screen.getByRole('heading',{name:'Исходный вариант'})).toBeVisible();expect(screen.getByRole('heading',{name:'Альтернативный вариант'})).toBeVisible();});
});
describe('qualified mathematical views',()=>{
 it('retains unary negation and every conditional branch in formal expression labels',()=>{expect(expressionText({op:'not',args:[{op:'var',name:'eligible'}]})).toBe('¬(eligible)');expect(expressionText({op:'ite',args:[{op:'var',name:'eligible'},{op:'const',value:true,value_type:'boolean'},{op:'const',value:false,value_type:'boolean'}]})).toBe('ite(eligible, true, false)');});
 it.each(['sat','unsat','unknown','not_run'] as const)('renders %s without changing solver status',status=>{const data=bundle();data.verifications![0].solver_status=status;wrap(<FormalStudio data={data}/>);expect(screen.getByText(status.toUpperCase(),{selector:'strong'})).toBeVisible();});
 it('shows actual core constraints and witness assignments',()=>{const data=bundle(),v=data.verifications![0];wrap(<FormalStudio data={data}/>);const core=v.conflicts![0].core;expect(screen.getByRole('button',{name:core.tracked_ids[0]})).toBeVisible();expect(screen.getByText('Состояние срабатывания от решателя')).toBeVisible();});
 it('does not force complex conditions into intervals',()=>{const rule=bundle().verifications![0].rules[0];expect(atomicInterval(rule)).toBeNull();});
 it('preserves inclusive and exclusive exact atomic boundaries',()=>{const rule=structuredClone(bundle().verifications![0].rules[0]);rule.condition.expression={op:'const',value:true,value_type:'boolean'};rule.consequence.expression={op:'lt',args:[{op:'var',name:'count'},{op:'const',value_type:'integer',value:'900719925474099312345'}]};expect(atomicInterval(rule)).toEqual({name:'count',operator:'lt',value:'900719925474099312345',inclusive:false});rule.consequence.expression.op='le';expect(atomicInterval(rule)?.inclusive).toBe(true);});
});
describe('evidence, correction and access boundaries',()=>{
 it('keeps verification dimensions separate and marks missing scope unavailable',()=>{const p=bundle().passports![0];const dimensions=evidenceDimensions(p);expect(dimensions).toHaveLength(8);expect(dimensions.find(d=>d.key==='scopeCompatibility')?.value).toBe('unavailable');expect(dimensions.find(d=>d.key==='semantic')?.value).toBe(p.decision.dimensions.semantic_support);});
 it('renders original evidence and stable source navigation',()=>{const data=bundle();wrap(<EvidenceStudio data={data}/>);expect(screen.getByRole('heading',{name:'Цепочка доказательств'})).toBeVisible();expect(screen.getAllByRole('link',{name:'Открыть исходный документ'})[0]).toHaveAttribute('href',expect.stringContaining('?block='));});
 it('renders real backend additions read-only without exposing edit controls',()=>{const diff=bundle().corrections![0].diffs![0];wrap(<RevisionDiff diff={diff}/>);expect(screen.getByRole('region',{name:'Сравнение требований'}).querySelectorAll('ins')).toHaveLength(diff.added.length);expect(screen.queryByRole('textbox')).not.toBeInTheDocument();});
 it('does not approve or apply through visualization controls',async()=>{const data=bundle(),w=data.corrections![0];vi.stubGlobal('fetch',vi.fn());wrap(<FlowStudio data={data} id={w.correction_id}/>);await userEvent.click(screen.getByRole('button',{name:/7\. Явное одобрение/}));expect(fetch).not.toHaveBeenCalled();expect(screen.queryByRole('textbox')).not.toBeInTheDocument();});
 it('shows recorded partial revalidation, never full resolution',async()=>{const data=bundle();wrap(<FlowStudio data={data} id={data.corrections![0].correction_id}/>);await userEvent.click(screen.getByRole('button',{name:'Результаты повторной проверки'}));expect(screen.getByText(/Необходимые проверки не завершены/)).toBeVisible();});
 it('does not fabricate missing workflow execution',()=>{const data=bundle();data.investigations=[];vi.stubGlobal('fetch',vi.fn(async()=>new Response(JSON.stringify({nodes:[],edges:[],executed:false}))));wrap(<CourtStudio data={data}/>);expect(screen.getByText(/Нет совместимого артефакта/)).toBeVisible();});
 it('supports expanded workspace and Escape by keyboard',async()=>{wrap(<StudioFrame title="Studio" data={bundle()}>Content</StudioFrame>);await userEvent.click(screen.getByRole('button',{name:'Развернуть рабочую область'}));expect(screen.getByRole('region',{name:'Studio'})).toHaveClass('studio-expanded');await userEvent.keyboard('{Escape}');expect(screen.getByRole('region',{name:'Studio'})).not.toHaveClass('studio-expanded');});
 it('keeps all newly added standard labels localized',()=>{localStorage.setItem('spectwin-language','en');wrap(<EvidenceStudio data={bundle()}/>);expect(screen.getByRole('heading',{name:'Evidence Passport Explorer'})).toBeVisible();expect(screen.getByRole('heading',{name:'Source integrity'})).toBeVisible();});
});
