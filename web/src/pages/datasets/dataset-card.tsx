import { HomeCard } from '@/components/home-card';
import { MoreButton } from '@/components/more-button';
import { SharedBadge } from '@/components/shared-badge';
import { Badge } from '@/components/ui/badge';
import { Card, CardContent } from '@/components/ui/card';
import { useNavigatePage } from '@/hooks/logic-hooks/navigate-hooks';
import { IDataset, IDatasetCategory } from '@/interfaces/database/dataset';
import { t } from 'i18next';
import { ChevronRight } from 'lucide-react';
import { DatasetId } from '../dataset/components/dataset-id';
import { DatasetDropdown } from './dataset-dropdown';
import { useRenameDataset } from './use-rename-dataset';

export type DatasetCardProps = {
  dataset: IDataset;
  categories?: IDatasetCategory[];
  canMove?: boolean;
  onMove?: (datasetId: string, categoryId: string | null) => Promise<unknown>;
} & Pick<ReturnType<typeof useRenameDataset>, 'showDatasetRenameModal'>;

const noopMoveDataset = async () => undefined;

export function DatasetCard({
  dataset,
  categories = [],
  canMove = false,
  onMove = noopMoveDataset,
  showDatasetRenameModal,
}: DatasetCardProps) {
  const { navigateToDataset } = useNavigatePage();

  return (
    <HomeCard
      data={{
        ...dataset,
        description: `${dataset.document_count} ${t('knowledgeDetails.files')}`,
      }}
      extra={<DatasetId id={dataset.id} compact />}
      moreDropdown={
        <DatasetDropdown
          showDatasetRenameModal={showDatasetRenameModal}
          dataset={dataset}
          categories={categories}
          canMove={canMove}
          onMove={onMove}
        >
          <MoreButton></MoreButton>
        </DatasetDropdown>
      }
      sharedBadge={
        <div className="flex items-center gap-1">
          <SharedBadge>{dataset.nickname}</SharedBadge>
          {dataset.team_name && (
            <Badge variant="success" title={dataset.team_name}>
              {dataset.team_name}
            </Badge>
          )}
        </div>
      }
      onClick={navigateToDataset(dataset.id)}
    />
  );
}

export function SeeAllCard() {
  const { navigateToDatasetList } = useNavigatePage();

  return (
    <Card
      className="w-full flex-none h-full cursor-pointer"
      onClick={() => navigateToDatasetList({ isCreate: false })}
    >
      <CardContent className="p-2.5 pt-1 w-full h-full flex items-center justify-center gap-1.5 text-text-secondary">
        {t('common.seeAll')} <ChevronRight className="size-4" />
      </CardContent>
    </Card>
  );
}
