import { Modal } from '@/components/ui/modal/modal';
import DOMPurify from 'dompurify';
import { isEmpty } from 'lodash';
import { useEffect, useRef } from 'react';
import { useTranslation } from 'react-i18next';
import { useNavigatePage } from './logic-hooks/navigate-hooks';

export const useWarnEmptyModel = (
  showEmptyModelWarn: boolean,
  embdId?: string,
  llmId?: string,
  loading?: boolean,
  sharedDataset = false,
) => {
  const { t } = useTranslation();
  const warnedRef = useRef(false);
  const { navigateToModelSetting } = useNavigatePage();

  useEffect(() => {
    if (
      showEmptyModelWarn &&
      !warnedRef.current &&
      !loading &&
      (isEmpty(embdId) || isEmpty(llmId)) &&
      typeof embdId === 'string' &&
      typeof llmId === 'string'
    ) {
      warnedRef.current = true;
      Modal.warning({
        title: t('common.warn'),
        content: (
          <div
            dangerouslySetInnerHTML={{
              __html: DOMPurify.sanitize(
                t(
                  sharedDataset
                    ? 'setting.sharedDatasetModelWarn'
                    : 'setting.modelProvidersWarn',
                ),
              ),
            }}
          ></div>
        ),
        closable: false,
        showCancel: false,
        onOk() {
          if (!sharedDataset) navigateToModelSetting();
        },
      });
    }
  }, [
    showEmptyModelWarn,
    embdId,
    llmId,
    loading,
    sharedDataset,
    navigateToModelSetting,
    t,
  ]);
};
