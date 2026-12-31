'use client';

import { zodResolver } from '@hookform/resolvers/zod';
import { useForm, useWatch } from 'react-hook-form';
import { z } from 'zod';

import { CrossLanguageFormField } from '@/components/cross-language-form-field';
import { FormContainer } from '@/components/form-container';
import {
  MetadataFilter,
  MetadataFilterSchema,
} from '@/components/metadata-filter';
import { RerankFormFields, initialTopKValue } from '@/components/rerank';
import {
  SimilaritySliderFormField,
  initialSimilarityThresholdValue,
  initialVectorSimilarityWeightValue,
} from '@/components/similarity-slider';
import { TopSelectFormItem } from '@/components/top-select';
import { ButtonLoading } from '@/components/ui/button';
import {
  Form,
  FormControl,
  FormField,
  FormItem,
  FormMessage,
} from '@/components/ui/form';
import { Textarea } from '@/components/ui/textarea';
import { UseKnowledgeGraphFormField } from '@/components/use-knowledge-graph-item';
import { useTestRetrieval } from '@/hooks/use-knowledge-request';
import { useFetchUserInfo } from '@/hooks/use-user-setting-request';
import { ITestRetrievalRequestBody } from '@/interfaces/request/knowledge';
import { trim } from 'lodash';
import { Send } from 'lucide-react';
import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useParams } from 'react-router';

type TestingFormProps = Pick<
  ReturnType<typeof useTestRetrieval>,
  'loading' | 'refetch' | 'setValues'
>;

// Keep test preferences local to this user and dataset. Never cache queries or filters.
const testPreferences = z.object({
  similarity_threshold: z.number().min(0).max(1),
  vector_similarity_weight: z.number().min(0).max(1),
  rerank_id: z.string().optional(),
  top_k: z.number().min(1).max(2048).optional(),
  use_kg: z.boolean().optional(),
  cross_languages: z.array(z.string()).optional(),
  size: z.number().optional(),
});

export default function TestingForm(props: TestingFormProps) {
  const { id } = useParams();
  const { data: user } = useFetchUserInfo();
  if (!id || !user?.id) return null;
  const storageKey = `retrieval-test:${user.id}:${id}`;
  return (
    <DatasetTestingForm
      key={storageKey}
      storageKey={storageKey}
      knowledgeBaseId={id}
      {...props}
    />
  );
}

function DatasetTestingForm({
  storageKey,
  knowledgeBaseId,
  loading,
  refetch,
  setValues,
}: TestingFormProps & { storageKey: string; knowledgeBaseId: string }) {
  const { t } = useTranslation();
  const [preferences] = useState(() => {
    try {
      return testPreferences.safeParse(
        JSON.parse(sessionStorage.getItem(storageKey) ?? 'null'),
      ).data;
    } catch {
      return undefined;
    }
  });

  const formSchema = testPreferences.extend({
    question: z.string().min(1, {
      message: t('knowledgeDetails.testTextPlaceholder'),
    }),
    dataset_ids: z.array(z.string()).optional(),
    ...MetadataFilterSchema,
  });

  const form = useForm<z.infer<typeof formSchema>>({
    resolver: zodResolver(formSchema),
    defaultValues: {
      ...initialSimilarityThresholdValue,
      ...initialVectorSimilarityWeightValue,
      ...initialTopKValue,
      use_kg: false,
      dataset_ids: [knowledgeBaseId],
      size: 10,
      ...preferences,
    },
  });

  const question = form.watch('question');

  const values = useWatch({ control: form.control });

  useEffect(() => {
    setValues(values as ITestRetrievalRequestBody);
  }, [setValues, values]);

  useEffect(() => {
    const subscription = form.watch((current, { name }) => {
      if (!name || !(name in testPreferences.shape)) return;
      const parsed = testPreferences.safeParse(current);
      if (parsed.success) {
        try {
          sessionStorage.setItem(storageKey, JSON.stringify(parsed.data));
        } catch {
          // Storage may be unavailable; the test form still works in memory.
        }
      }
    });
    return () => subscription.unsubscribe();
  }, [form, storageKey]);

  function onSubmit() {
    refetch();
  }

  return (
    <Form {...form}>
      <form
        className="size-full flex flex-col"
        onSubmit={form.handleSubmit(onSubmit)}
      >
        <div className="px-5 h-0 flex-1">
          <FormContainer className="p-5 h-full overflow-auto">
            <SimilaritySliderFormField
              isTooltipShown={true}
            ></SimilaritySliderFormField>
            <RerankFormFields datasetId={knowledgeBaseId} />
            <UseKnowledgeGraphFormField name="use_kg"></UseKnowledgeGraphFormField>
            <CrossLanguageFormField
              name={'cross_languages'}
            ></CrossLanguageFormField>
            <MetadataFilter prefix=""></MetadataFilter>
            <TopSelectFormItem></TopSelectFormItem>
          </FormContainer>
        </div>

        <footer className="flex-0 p-5">
          <FormField
            control={form.control}
            name="question"
            render={({ field }) => (
              <FormItem>
                <FormControl>
                  <Textarea {...field}></Textarea>
                </FormControl>

                <FormMessage />
              </FormItem>
            )}
          />

          <div className="mt-2.5 text-end">
            <ButtonLoading
              type="submit"
              disabled={!trim(question)}
              loading={loading}
            >
              {/* {!loading && <CirclePlay />} */}
              {t('knowledgeDetails.testingLabel')}
              <Send />
            </ButtonLoading>
          </div>
        </footer>
      </form>
    </Form>
  );
}
