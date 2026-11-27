import {Suspense,lazy} from 'react';
import type {Bundle} from '../api/client';
import {Loading} from '../components/ui';
const Graph=lazy(()=>import('./GraphStudio'));
const Simulation=lazy(()=>import('./SimulationStudio'));
const Formal=lazy(()=>import('./FormalStudio'));
const Court=lazy(()=>import('./CourtStudio'));
const Evidence=lazy(()=>import('./EvidenceStudio'));
const Flow=lazy(()=>import('./FlowStudio'));
export default function StudioHost({resource,data,id}:{resource:string;data:Bundle;id?:string}){const Component=({graphs:Graph,simulations:Simulation,verifications:Formal,investigations:Court,evidence:Evidence,corrections:Flow} as Partial<Record<string,typeof Graph>>)[resource];return Component&&(resource!=='corrections'||id)?<Suspense fallback={<Loading/>}><Component key={`${resource}-${data.document?.content.fingerprint}-${id||'list'}`} data={data} id={id}/></Suspense>:null;}
