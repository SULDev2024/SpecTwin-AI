import {useQuery} from '@tanstack/react-query';
import {apiBase, request} from '../api/client';
import {usePreferences} from '../state';
import {KeyValues, Notice, PageHeader, Panel} from '../components/ui';

export default function Settings() {
  const {t, language, setLanguage, theme, setTheme} = usePreferences();
  const health = useQuery({queryKey: ['health'], queryFn: ({signal}) => request<{status: string}>('/health', {signal})});
  return <><PageHeader title={t('settings')} description={t('noSecrets')}/><div className="settings-grid"><Panel title={t('theme')}><div className="form-stack"><label className="form-field">{t('theme')}<select value={theme} onChange={e => setTheme(e.target.value as typeof theme)}>{(['light', 'dark', 'system'] as const).map(v => <option value={v} key={v}>{t(v)}</option>)}</select></label><label className="form-field">{t('language')}<select value={language} onChange={e => setLanguage(e.target.value as typeof language)}><option value="ru">Русский</option><option value="en">English</option></select></label><label className="form-field">{t('safeMode')}<select disabled value="document_only"><option value="document_only">{t('documentOnly')}</option></select></label></div></Panel><Panel title={t('apiConnection')}><KeyValues rows={[[t('apiConnection'), apiBase || window.location.origin], [t('status'), health.isSuccess && health.data.status === 'ok' ? t('connected') : health.isPending ? t('connecting') : t('unavailable')], [t('model'), 'Gemini 2.5 Flash'], [t('version'), 'SpecTwin 12.0.0']]}/><Notice tone="warning">{t('liveBlocked')}</Notice><p className="upload-help" style={{marginTop: 14}}>{t('noSecrets')}</p></Panel></div></>;
}
