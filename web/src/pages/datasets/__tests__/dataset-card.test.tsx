import { TooltipProvider } from '@/components/ui/tooltip';
import { fireEvent, render, screen } from '@testing-library/react';
import copy from 'copy-to-clipboard';

import { DatasetCard } from '../dataset-card';

const React = jest.requireActual<typeof import('react')>('react');
(globalThis as any).React = React;

const mockNavigate = jest.fn();

jest.mock('copy-to-clipboard', () => jest.fn(() => true));

jest.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

jest.mock('@/hooks/logic-hooks/navigate-hooks', () => ({
  useNavigatePage: () => ({ navigateToDataset: () => mockNavigate }),
}));

jest.mock('@/components/more-button', () => ({
  MoreButton: () => <button>menu</button>,
}));

jest.mock('@/components/shared-badge', () => ({
  SharedBadge: () => null,
}));

jest.mock('../dataset-dropdown', () => ({
  DatasetDropdown: ({
    children,
    categories,
    canMove,
    onMove,
  }: React.PropsWithChildren<{
    categories?: unknown[];
    canMove?: boolean;
    onMove?: unknown;
  }>) => (
    <div
      data-testid="dataset-dropdown"
      data-category-count={categories?.length ?? -1}
      data-can-move={String(canMove)}
      data-has-move-handler={String(typeof onMove === 'function')}
    >
      {children}
    </div>
  ),
}));

describe('DatasetCard', () => {
  it('shows and copies the full dataset ID without opening the card', () => {
    const id = '0123456789abcdef0123456789abcdef';
    render(
      <DatasetCard
        dataset={
          {
            id,
            name: 'Policies',
            document_count: 2,
            tenant_id: 'owner-1',
          } as any
        }
        showDatasetRenameModal={jest.fn()}
      />,
      { wrapper: TooltipProvider },
    );

    expect(screen.getByText(id)).toHaveAttribute('title', id);
    fireEvent.click(screen.getByRole('button', { name: /ID/ }));
    expect(copy).toHaveBeenCalledWith(id, undefined);
    expect(mockNavigate).not.toHaveBeenCalled();
    fireEvent.click(screen.getByText('Policies'));
    expect(mockNavigate).toHaveBeenCalledTimes(1);
  });

  it('shows a distinct assigned team badge alongside the owner badge', () => {
    render(
      <DatasetCard
        {...({
          dataset: {
            id: 'kb-1',
            document_count: 2,
            nickname: '知识库所有者',
            team_name: 'HR 团队',
          },
          showDatasetRenameModal: jest.fn(),
        } as any)}
      />,
      { wrapper: TooltipProvider },
    );

    expect(screen.getByText('HR 团队')).toBeInTheDocument();
  });

  it('keeps homepage cards usable without category controls', () => {
    render(
      <DatasetCard
        {...({
          dataset: {
            id: 'dataset-1',
            document_count: 0,
          },
          showDatasetRenameModal: jest.fn(),
        } as any)}
      />,
      { wrapper: TooltipProvider },
    );

    expect(screen.getByTestId('dataset-dropdown')).toHaveAttribute(
      'data-category-count',
      '0',
    );
    expect(screen.getByTestId('dataset-dropdown')).toHaveAttribute(
      'data-can-move',
      'false',
    );
    expect(screen.getByTestId('dataset-dropdown')).toHaveAttribute(
      'data-has-move-handler',
      'true',
    );
  });
});
