import { useFetchAllAddedModels } from '@/hooks/use-llm-request';
import { useFetchUserInfo } from '@/hooks/use-user-setting-request';
import { fireEvent, render, screen } from '@testing-library/react';
import { useParams } from 'react-router';
import TestingForm from './testing-form';

jest.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));
jest.mock('react-router', () => ({ useParams: jest.fn() }));
jest.mock('@/hooks/use-user-setting-request', () => ({
  useFetchUserInfo: jest.fn(),
}));
jest.mock('@/hooks/use-llm-request', () => ({
  useFetchAllAddedModels: jest.fn(),
}));
jest.mock('@/hooks/common-hooks', () => ({
  useTranslate: () => ({ t: (key: string) => key }),
}));
jest.mock('@/components/ui/tooltip', () => ({
  FormTooltip: () => null,
  Tooltip: () => null,
}));
jest.mock('@/components/ui/button', () => ({ ButtonLoading: () => null }));
jest.mock('@/components/cross-language-form-field', () => ({
  CrossLanguageFormField: () => null,
}));
jest.mock('@/components/metadata-filter', () => ({
  MetadataFilter: () => null,
  MetadataFilterSchema: {},
}));
jest.mock('@/components/top-select', () => ({ TopSelectFormItem: () => null }));
jest.mock('@/components/svg-icon', () => ({ LlmIcon: () => null }));
jest.mock('@/utils/form', () => ({
  prefixName: (prefix: string, name: string) => prefix + name,
}));
jest.mock('@/components/tree-select', () => ({
  TreeSelect: ({ data, onChange }: any) => {
    const model = data[0].children[0].children[0];
    return (
      <button type="button" onClick={() => onChange(model.id)}>
        {model.title}
      </button>
    );
  },
}));

beforeEach(() => {
  sessionStorage.clear();
  Object.assign(globalThis, {
    ResizeObserver: class {
      observe() {}
      unobserve() {}
      disconnect() {}
    },
  });
  (useParams as jest.Mock).mockReturnValue({ id: 'kb-1' });
  (useFetchUserInfo as jest.Mock).mockReturnValue({ data: { id: 'alice' } });
  (useFetchAllAddedModels as jest.Mock).mockReturnValue({
    data: [
      {
        name: 'qwen3-rerank',
        instance_name: 'Qwen',
        provider_name: 'Tongyi-Qianwen',
        model_type: ['rerank'],
      },
    ],
  });
});

it('uses dataset rerank models and restores only this user and dataset’s test preferences', () => {
  const setValues = jest.fn();
  const element = (
    <TestingForm loading={false} refetch={jest.fn()} setValues={setValues} />
  );
  const view = render(element);
  expect(useFetchAllAddedModels).toHaveBeenCalledWith('rerank', 'kb-1');
  fireEvent.change(screen.getByRole('textbox'), {
    target: { value: 'private question' },
  });
  const [threshold, weight] = screen.getAllByRole('slider');
  fireEvent.keyDown(threshold, { key: 'ArrowRight' });
  fireEvent.keyDown(weight, { key: 'ArrowRight' });
  fireEvent.click(screen.getByRole('switch'));
  fireEvent.click(screen.getByText('qwen3-rerank'));
  const adjusted = expect.objectContaining({
    similarity_threshold: 0.21,
    vector_similarity_weight: 0.31,
    use_kg: true,
    rerank_id: 'qwen3-rerank@Qwen@Tongyi-Qianwen',
  });
  expect(setValues).toHaveBeenLastCalledWith(adjusted);
  expect(sessionStorage.getItem('retrieval-test:alice:kb-1')).not.toContain(
    'private question',
  );
  view.unmount();
  const again = render(element);
  expect(setValues).toHaveBeenLastCalledWith(adjusted);
  expect(screen.getByRole('textbox')).toHaveValue('');
  again.unmount();
  const defaults = expect.objectContaining({
    similarity_threshold: 0.2,
    vector_similarity_weight: 0.3,
    use_kg: false,
  });
  (useParams as jest.Mock).mockReturnValue({ id: 'kb-2' });
  const other = render(element);
  expect(setValues).toHaveBeenLastCalledWith(defaults);
  other.unmount();
  (useParams as jest.Mock).mockReturnValue({ id: 'kb-1' });
  (useFetchUserInfo as jest.Mock).mockReturnValue({ data: { id: 'bob' } });
  render(element);
  expect(setValues).toHaveBeenLastCalledWith(defaults);
});
