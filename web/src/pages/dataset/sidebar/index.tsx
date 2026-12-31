import { isEmpty } from 'lodash';

import { useMemo } from 'react';
import { useTranslation } from 'react-i18next';

import {
  LucideFolderOpen,
  LucideLogs,
  LucideSettings,
  LucideTextSearch,
} from 'lucide-react';

import { IconFontFill } from '@/components/icon-font';
import { RAGFlowAvatar } from '@/components/ragflow-avatar';
import { Button } from '@/components/ui/button';
import { useSecondPathName } from '@/hooks/route-hook';
import { useFetchKnowledgeGraph } from '@/hooks/use-knowledge-request';
import { useFetchUserInfo } from '@/hooks/use-user-setting-request';
import { cn, formatBytes } from '@/lib/utils';
import { Routes } from '@/routes';
import { formatPureDate } from '@/utils/date';

import { IDataset } from '@/interfaces/database/dataset';
import { useParams } from 'react-router';
import { DatasetId } from '../components/dataset-id';
import { canConfigureDataset } from '../configuration-access';

type PropType = {
  refreshCount?: number;
  dataset: IDataset;
};

export function SideBar({ dataset: data }: PropType) {
  const pathName = useSecondPathName();
  const { id } = useParams();
  const { data: routerData } = useFetchKnowledgeGraph();
  const { data: userInfo } = useFetchUserInfo();
  const { t } = useTranslation();
  const canConfigure = canConfigureDataset(data, userInfo?.id);

  const items = useMemo(() => {
    const list = [
      {
        icon: <LucideFolderOpen className="size-[1em]" />,
        label: t(`knowledgeDetails.subbarFiles`),
        key: Routes.Files,
      },
      {
        icon: <LucideTextSearch className="size-[1em]" />,
        label: t(`knowledgeDetails.testing`),
        key: Routes.DatasetTesting,
      },
      {
        icon: <LucideLogs className="size-[1em]" />,
        label: t(`knowledgeDetails.overview`),
        key: Routes.DataSetOverview,
      },
    ];

    if (canConfigure) {
      list.push({
        icon: <LucideSettings className="size-[1em]" />,
        label: t(`knowledgeDetails.configuration`),
        key: Routes.DataSetSetting,
      });
    }

    if (!isEmpty(routerData?.graph)) {
      list.push({
        icon: <IconFontFill name="knowledgegraph" className="size-[1em]" />,
        label: t(`knowledgeDetails.knowledgeGraph`),
        key: Routes.KnowledgeGraph,
      });
    }

    return list;
  }, [t, routerData, canConfigure]);

  return (
    <aside className="relative flex w-full shrink-0 flex-col border-b border-border-button lg:w-64 lg:border-b-0">
      <header
        className="grid grid-cols-[auto_1fr] grid-rows-[auto_auto] gap-x-3 px-4 pb-2 lg:px-5 lg:pb-4"
        style={{
          gridTemplateAreas: '"avatar title" "avatar stats"',
        }}
      >
        <RAGFlowAvatar
          avatar={data.avatar}
          name={data.name}
          className="size-10 lg:size-16"
          style={{ gridArea: 'avatar' }}
        />

        <h3
          className="overflow-hidden text-ellipsis text-base font-semibold text-text-primary line-clamp-1 lg:text-lg"
          style={{ gridArea: 'title' }}
        >
          {data.name}
        </h3>

        <div
          className="hidden self-end overflow-hidden text-xs text-text-secondary lg:block"
          style={{ gridArea: 'stats' }}
        >
          <div className="flex justify-between">
            <span>
              {data.document_count} {t('knowledgeDetails.files')}
            </span>
            <span>{data.size ? formatBytes(data.size) : ''}</span>
          </div>

          <div className="mt-0.5">
            {t('knowledgeDetails.created')} {formatPureDate(data.create_time)}
          </div>
        </div>
        <div className="col-span-full mt-2 min-w-0">
          <DatasetId id={data.id} />
        </div>
      </header>

      <nav className="overflow-x-auto px-4 pb-2 pt-1 lg:overflow-y-auto lg:px-5 lg:pb-5">
        <ul className="flex gap-1 lg:block lg:space-y-5">
          {items.map((item) => {
            const active = '/' + pathName === item.key;

            return (
              <li key={item.key} className="shrink-0">
                <Button
                  asLink
                  block
                  variant="ghost"
                  className={cn(
                    'relative h-10 w-auto justify-start gap-2.5 px-3 text-sm lg:w-full lg:text-base',
                    active && 'bg-bg-card text-text-primary',
                  )}
                  to={`${Routes.DatasetBase}${item.key}/${id}`}
                >
                  {item.icon}
                  <span>{item.label}</span>
                </Button>
              </li>
            );
          })}
        </ul>
      </nav>
    </aside>
  );
}
