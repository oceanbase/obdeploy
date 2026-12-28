import { Button, Space } from 'antd';
import { useMemo } from 'react';
import { useModel } from '@umijs/max';
import { createDeploymentConfig } from '@/services/ob-deploy-web/Deployments';
import { buildTopoDataFromConfig } from './configDataHelper';
import styles from './index.less';
import { intl } from '@/utils/intl';
import { getErrorInfo, handleQuit } from '@/utils';
import { formatConfigData } from '../CheckInfo';
import { getPublicKey } from '@/services/ob-deploy-web/Common';
import useRequest from '@/utils/useRequest';

import TopologyGraph from './TopologyGraph';

interface TopoProps {
  loading?: boolean;
}

export default function TopoComponent({ loading }: TopoProps) {
  const {
    configData,
    handleQuitProgress,
    setCurrentStep,
    setErrorVisible,
    setErrorsList,
    errorsList,
    scenarioParam,
  } = useModel('global');

  const { oceanbase } = configData?.components || {};
  // 从 configData 构建拓扑图数据
  const configTopoData = useMemo(() => {
    if (configData) {
      return buildTopoDataFromConfig(configData);
    }
    return null;
  }, [configData]);

  const { run: handleCreateConfig, loading: createConfigLoading } = useRequest(
    createDeploymentConfig,
    {
      onSuccess: ({ success }: API.OBResponse) => {
        if (success) {
          setCurrentStep(5);
        }
      },
      onError: (e: any) => {
        const errorInfo = getErrorInfo(e);
        setErrorVisible(true);
        setErrorsList([...errorsList, errorInfo]);
      },
    },
  );

  const prevStep = () => {
    setCurrentStep(3);
    window.scrollTo(0, 0);
  };

  const handlePreCheck = async () => {
    const { data: publicKey } = await getPublicKey();
    handleCreateConfig(
      { name: oceanbase?.appname },
      formatConfigData(configData, scenarioParam, publicKey),
    );
  };

  return (
    <TopologyGraph data={configTopoData} loading={loading}>
      <footer className={styles.pageFooterContainer}>
        <div className={styles.pageFooter}>
          <Space className={styles.foolterAction}>
            <Button
              onClick={() => handleQuit(handleQuitProgress, setCurrentStep)}
              data-aspm-click="c307504.d317275"
              data-aspm-desc={intl.formatMessage({
                id: 'OBD.pages.components.CheckInfo.PreCheckExit',
                defaultMessage: '预检查-退出',
              })}
              data-aspm-param={``}
              data-aspm-expo
            >
              {intl.formatMessage({
                id: 'OBD.pages.components.CheckInfo.Exit',
                defaultMessage: '退出',
              })}
            </Button>
            <Button
              onClick={prevStep}
              data-aspm-click="c307504.d317274"
              data-aspm-desc={intl.formatMessage({
                id: 'OBD.pages.components.CheckInfo.PreCheckPreviousStep',
                defaultMessage: '预检查-上一步',
              })}
              data-aspm-param={``}
              data-aspm-expo
            >
              {intl.formatMessage({
                id: 'OBD.pages.components.CheckInfo.PreviousStep',
                defaultMessage: '上一步',
              })}
            </Button>
            <Button
              type="primary"
              onClick={handlePreCheck}
              loading={createConfigLoading}
              data-aspm-click="c307504.d317273"
              data-aspm-desc={intl.formatMessage({
                id: 'OBD.pages.components.CheckInfo.PreCheck',
                defaultMessage: '预检查-预检查',
              })}
              data-aspm-param={``}
              data-aspm-expo
            >
              {intl.formatMessage({
                id: 'OBD.pages.components.CheckInfo.PreCheck.1',
                defaultMessage: '预检查',
              })}
            </Button>

          </Space>
        </div>
      </footer>
    </TopologyGraph>
  );
}
