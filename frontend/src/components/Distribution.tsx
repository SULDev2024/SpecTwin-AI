import {BarChart, Bar, XAxis, YAxis, Tooltip, ResponsiveContainer} from 'recharts';
import {usePreferences} from '../state';
import {translatedStatus} from '../i18n';

export default function Distribution({counts}: {counts: Record<string, number>}) {
  const {language, t} = usePreferences();
  const data = Object.entries(counts).map(([category, count]) => ({category: translatedStatus(category, language), count}));
  return <div role="img" aria-label={Object.entries(counts).map(([category, count]) => `${translatedStatus(category, language)}: ${count}`).join(', ')}><div className="chart-frame"><ResponsiveContainer width="100%" height="100%"><BarChart layout="vertical" data={data} margin={{top: 8, right: 22, bottom: 0, left: 0}} accessibilityLayer><XAxis type="number" allowDecimals={false} axisLine={false} tickLine={false} tick={{fontSize: 9, fill: 'var(--muted)'}}/><YAxis type="category" dataKey="category" width={language === 'ru' ? 149 : 130} axisLine={false} tickLine={false} tick={{fontSize: 9, fill: 'var(--muted)'}}/><Tooltip cursor={{fill: 'var(--surface-soft)'}} contentStyle={{background: 'var(--surface)', border: '1px solid var(--border)', borderRadius: 8, fontSize: 11}}/><Bar name={t('potential')} dataKey="count" fill="var(--primary)" radius={[0, 4, 4, 0]} barSize={14} isAnimationActive={false}/></BarChart></ResponsiveContainer></div></div>;
}
