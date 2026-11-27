import type {Bundle, Model} from './api/client';

export function syntheticData(data: Bundle) {
  return Boolean(data.workspace.provenance.includes('synthetic') ||
    data.analysis?.request.mode === 'fixture' || data.reports?.some(r => r.metadata.synthetic) ||
    data.passports?.some(p => p.provenance.mode === 'fixture') ||
    data.corrections?.some(w => w.request.provenance === 'synthetic_fixture') ||
    data.simulations?.some(s => s.scenario.provenance.kind === 'synthetic') ||
    data.verifications?.some(v => v.rules.some(r => r.provenance.method === 'synthetic')));
}

export function view(data: Bundle) {
  const report = data.reports?.find(r => !data.analysis || r.metadata.analysis_id === data.analysis.analysis_id);
  const analysis = data.analysis;
  const findings: Model<'DefectFinding'>[] = [...new Map([
    ...(data.passports?.map(p => p.finding) || []), ...(analysis?.findings || []),
    ...(report?.findings.map(x => x.finding) || []),
  ].map(f => [f.finding_id, f])).values()];
  return {
    report, analysis, findings,
    requirements: report?.requirements || analysis?.requirements?.map(r => ({
      requirement_id: r.requirement_id, original_identifier: r.original_identifier || null,
      original_text: r.original_source_text, statement: r.statement, category: r.category,
      sources: r.evidence.map(e => e.reference),
      assessment: analysis.assessments?.find(a => a.requirement_id === r.requirement_id) || null,
      finding_ids: findings.filter(f => f.requirement_ids.includes(r.requirement_id)).map(f => f.finding_id),
    })) || [],
    requirementCount: report?.summary.requirement_count ?? analysis?.requirements?.length ?? null,
    assessedCount: report?.summary.assessed_count ?? analysis?.assessments?.length ?? null,
    potentialCount: report || analysis || data.passports?.length ? findings.filter(f => !data.passports?.some(p => p.finding_id === f.finding_id && p.decision.status === 'rejected_unsupported_claim')).length : null,
    clarificationCount: report?.summary.clarification_count ?? (data.corrections?.length ? data.corrections.reduce((n, w) => n + (w.questions?.length || 0), 0) : null),
    coverage: report?.coverage,
    rejected: report?.rejected || analysis?.rejected || [],
  };
}
export function date(value: string | undefined, language: 'ru' | 'en') {
  if (!value) return '—';
  return new Intl.DateTimeFormat(language === 'ru' ? 'ru-RU' : 'en-GB', {dateStyle: 'medium', timeStyle: 'short'}).format(new Date(value));
}
export function bytes(value: number) {return `${(value / 1024).toFixed(1)} KiB`;}
