import { PermissionRole } from '@/constants/permission';
import type { IDataset } from '@/interfaces/database/dataset';

// The detail API returns team datasets only to their current members.
export function canConfigureDataset(dataset: IDataset, userId?: string) {
  return Boolean(
    userId &&
    dataset.id &&
    dataset.tenant_id &&
    (dataset.tenant_id === userId ||
      (dataset.permission === PermissionRole.Team && dataset.team_id)),
  );
}
