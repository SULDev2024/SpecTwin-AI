import {Link} from 'react-router-dom';
import {usePreferences} from '../state';
import {Empty} from '../components/ui';

export default function NotFound() {const {t} = usePreferences(); return <><Empty title={t('notFound')} description={t('notFoundDescription')}/><Link className="button primary" to="/">{t('back')}</Link></>;}
