import { Modal } from '@/components/ui/modal/modal';
import { KnowledgeBaseProvider } from '@/pages/dataset/contexts/knowledge-base-context';
import userService from '@/services/user-service';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { renderHook, waitFor } from '@testing-library/react';

import { useSelectParserList } from '../use-user-setting-request';

type IDataset = import('@/interfaces/database/dataset').IDataset;
type ReactNode = import('react').ReactNode;

(globalThis as any).React = jest.requireActual('react');
const mockNavigate = jest.fn();
jest.mock('../logic-hooks/navigate-hooks', () => ({
  useNavigatePage: () => ({ navigateToModelSetting: mockNavigate }),
}));
jest.mock('@/components/ui/modal/modal', () => ({
  Modal: { warning: jest.fn() },
}));
jest.mock('@/components/ui/message', () => ({ __esModule: true, default: {} }));
jest.mock('@/services/user-service', () => ({
  __esModule: true,
  default: { getTenantInfo: jest.fn() },
}));
jest.mock('@/locales/config', () => ({
  DEFAULT_LANGUAGE_CODE: 'en',
  supportedLanguages: [],
}));
jest.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

const defaults = {
  embd_id: 'owner-embedding',
  llm_id: 'owner-chat',
  parser_ids: 'naive:Owner parser',
};
const member = { id: 'shared', model_defaults: defaults };
const renderParsers = (dataset: Partial<IDataset>) => {
  const client = new QueryClient();
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>
      <KnowledgeBaseProvider
        knowledgeBase={dataset as IDataset}
        loading={false}
      >
        {children}
      </KnowledgeBaseProvider>
    </QueryClientProvider>
  );
  return renderHook(useSelectParserList, { wrapper });
};

beforeEach(() => {
  jest.clearAllMocks();
  (userService.getTenantInfo as jest.Mock).mockResolvedValue({
    data: { code: 0, data: { embd_id: '', llm_id: '' } },
  });
});
it('uses the shared parser settings without checking member model providers', () => {
  const { result } = renderParsers(member);
  expect(result.current).toEqual([{ value: 'naive', label: 'Owner parser' }]);
  expect(userService.getTenantInfo).not.toHaveBeenCalled();
  expect(Modal.warning).not.toHaveBeenCalled();
});
it('prefers models explicitly set on the dataset to empty owner defaults', () => {
  renderParsers({
    ...member,
    embedding_model: 'kb-embed',
    parser_config: { llm_id: 'kb-chat' } as IDataset['parser_config'],
    model_defaults: { ...defaults, embd_id: '', llm_id: '' },
  });
  expect(Modal.warning).not.toHaveBeenCalled();
});
it('never redirects a member to personal settings when owner models are missing', () => {
  renderParsers({ ...member, model_defaults: { ...defaults, llm_id: '' } });
  expect(Modal.warning).toHaveBeenCalledTimes(1);
  (Modal.warning as jest.Mock).mock.calls[0][0].onOk();
  expect(mockNavigate).not.toHaveBeenCalled();
});
it('retains the model setup prompt on personal datasets', async () => {
  renderParsers({ id: 'personal' });
  await waitFor(() => expect(Modal.warning).toHaveBeenCalledTimes(1));
  (Modal.warning as jest.Mock).mock.calls[0][0].onOk();
  expect(mockNavigate).toHaveBeenCalledTimes(1);
});
