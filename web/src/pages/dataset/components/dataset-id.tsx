import CopyToClipboard from '@/components/copy-to-clipboard';
import { useTranslation } from 'react-i18next';

export function DatasetId({
  id,
  compact = false,
}: {
  id: string;
  compact?: boolean;
}) {
  const { t } = useTranslation();

  if (!id) return null;

  return (
    <div
      className="flex min-w-0 items-center gap-1 text-xs text-text-secondary"
      onClick={(event) => event.stopPropagation()}
    >
      <span>ID</span>
      <code
        title={id}
        className={compact ? 'truncate select-all' : 'break-all select-all'}
      >
        {id}
      </code>
      <CopyToClipboard
        text={id}
        type="button"
        aria-label={`${t('common.copy')} ${t('header.dataset')} ID`}
        variant="ghost"
        size="icon-xs"
      />
    </div>
  );
}
