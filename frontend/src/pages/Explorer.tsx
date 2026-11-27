import {useParams} from 'react-router-dom';
import {useBundle} from '../state';
import {ErrorState, Loading} from '../components/ui';
import Findings from './Findings';
import Investigations from './Investigations';
import Corrections from './Corrections';
import {Evidence, Graphs, Simulations, Verifications} from './Artifacts';
import StudioHost from '../studios/StudioHost';

export default function Explorer({resource}: {resource: string}) {
  const {id} = useParams(), query = useBundle();
  if (query.isPending) return <Loading/>;
  if (query.isError) return <ErrorState retry={() => void query.refetch()}/>;
  const Page = {findings: Findings, investigations: Investigations, graphs: Graphs,
    verifications: Verifications, simulations: Simulations, evidence: Evidence,
    corrections: Corrections}[resource] || Findings;
  return <div className="explorer-layout"><StudioHost resource={resource} data={query.data} id={id}/><Page data={query.data} id={id}/></div>;
}
