import CustomFooter from '@/component/CustomFooter';
import Steps from '@/component/Steps';
import {
  closeOmsScaleOut,
  getOmsScaleOutContext,
  getOmsScaleOutOperation,
  previewOmsScaleOutClose,
  precheckOmsScaleOut,
  resumeOmsScaleOut,
  startOmsScaleOut,
} from '@/services/ob-deploy-web/omsScaleOut';
import { getOmsDeployments } from '@/services/ob-deploy-web/oms';
import { errorHandler } from '@/utils';
import { ProCard } from '@ant-design/pro-components';
import { history, useModel } from '@umijs/max';
import { useRequest } from 'ahooks';
import {
  Alert,
  Button,
  Checkbox,
  Descriptions,
  Empty,
  Input,
  Modal,
  Radio,
  Select,
  Space,
  Spin,
  Table,
  Tag,
  Typography,
} from 'antd';
import type { ColumnsType } from 'antd/es/table';
import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import styles from './ScaleOut.less';
import {
  formatPrecheckDetails,
  formatRegion,
  formatScaleOutMessage as t,
  formatScaleOutReason,
  formatScaleOutTitle,
  type ScaleOutMessageKey,
} from './scaleOutI18n';
import ScaleOutProgress, { POLL_SECONDS } from './ScaleOutProgress';
import ScaleOutTakeover from './ScaleOutTakeover';
import ScaleOutTopology from './ScaleOutTopology';

const { Text } = Typography;
const stepTitles: ScaleOutMessageKey[] = [
  'SelectDeployment',
  'ConfigureTarget',
  'ConfirmPrecheck',
  'ExecuteScaleOut',
  'ViewResults',
];
const stepKeys = stepTitles.map((_, index) => index + 1);

const uuid = () =>
  'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, (char) => {
    const random = Math.floor(Math.random() * 16);
    const value = char === 'x' ? random : (random & 0x3) | 0x8;
    return value.toString(16);
  });

type ScaleOutMode = 'add_nodes' | 'add_region';

type DraftRow = {
  cm_location: number;
  ip: string;
  mount_path: string;
  cm_region?: string;
  cm_region_cn?: string;
  cm_url?: string;
  drc_cm_heartbeat_db?: string;
};

const createNodeDraft = (region: API.OmsScaleOutRegion): DraftRow => ({
  cm_location: region.cm_location,
  ip: '',
  mount_path: '/data/oms',
  cm_url: region.cm_nodes.length === 1 ? region.cm_url : undefined,
});

const newRegionDraft = (): DraftRow => ({
  cm_location: 0, ip: '', mount_path: '/data/oms', cm_region: '',
  cm_region_cn: '', cm_url: '', drc_cm_heartbeat_db: '',
});

type OperationRow = API.OmsScaleOutRegionResult & { key: string };
type DeploymentOption = Pick<API.Deployment, 'name'> & {
  component?: string;
  version?: string;
};

const STATUS_LABELS: Record<string, ScaleOutMessageKey> = {
  RUNNING: 'Running',
  WAITING: 'Waiting',
  SUCCESS: 'Success',
  FAILED: 'Failed',
  PARTIALLY_COMPLETED: 'PartiallyCompleted',
};

const PHASE_LABELS: Record<string, ScaleOutMessageKey> = {
  STARTED: 'Accepted',
  UNCONFIRMED: 'Unconfirmed',
  PRECHECK: 'TargetPrecheck',
  DISTRIBUTE_CONFIG: 'DistributeConfig',
  START_AND_INIT: 'StartAndInit',
  VERIFY: 'Verify',
  COMPLETED: 'Completed',
  FAILED: 'Failed',
};

const RESULT_LABELS: Record<string, ScaleOutMessageKey> = {
  RUNNING: 'Running',
  PASSED: 'Passed',
  SUCCESS: 'Passed',
  FAILED: 'Failed',
};

const SCHEDULING_LABELS: Record<string, ScaleOutMessageKey> = {
  PENDING: 'Pending',
  READY: 'SchedulingReady',
  NOT_READY: 'SchedulingNotReady',
  PENDING_MANUAL_VERIFICATION: 'PendingManualVerification',
  NOT_REGISTERED: 'NotRegistered',
  UNKNOWN: 'Unknown',
};

const COMMIT_LABELS: Record<string, ScaleOutMessageKey> = {
  PENDING: 'Pending',
  READY_TO_COMMIT: 'ReadyToCommit',
  COMMITTED: 'Committed',
  PARTIAL: 'Partial',
};

const DISPOSITION_LABELS: Record<string, ScaleOutMessageKey> = {
  RETAINED: 'Retained',
  DISCARDED: 'Discarded',
};

const CHECK_LABELS: Record<string, ScaleOutMessageKey> = {
  default_region: 'DefaultRegionCheck',
  heartbeat_db: 'HeartbeatDatabaseCheck',
  unique_location: 'RegionCodeCheck',
  metadb: 'MetaDbCheck',
  influxdb: 'InfluxDbCheck',
  container: 'ContainerName',
  directory: 'DataDirectory',
  region_endpoint: 'RegionEndpointCheck',
};

function labelFor(labels: Record<string, ScaleOutMessageKey>, value?: string) {
  if (!value) return '-';
  return Object.prototype.hasOwnProperty.call(labels, value) ? t(labels[value]) : value;
}

function statusTag(labels: Record<string, ScaleOutMessageKey>, value?: string) {
  const success = value === 'SUCCESS' || value === 'PASSED';
  const failed = value === 'FAILED';
  return (
    <Tag className={success ? 'green-tag' : failed ? 'red-tag' : 'default-tag'}>
      {labelFor(labels, value)}
    </Tag>
  );
}

export default function OmsScaleOut() {
  const { setErrorVisible, setErrorsList, errorsList } = useModel('global');
  const [deployName, setDeployName] = useState<string | undefined>(() =>
    new URLSearchParams(history.location.search).get('deployment') || undefined,
  );
  const [external, setExternal] = useState(false);
  const [takingOver, setTakingOver] = useState(false);
  const [imported, setImported] = useState<DeploymentOption>();
  const [mode, setMode] = useState<ScaleOutMode>('add_nodes');
  const [context, setContext] = useState<API.OmsScaleOutContext>();
  const [drafts, setDrafts] = useState<DraftRow[]>([]);
  const [newRegion, setNewRegion] = useState<DraftRow>(newRegionDraft);
  const [precheck, setPrecheck] = useState<API.OmsScaleOutPrecheck>();
  const [precheckError, setPrecheckError] = useState<string>();
  const precheckAlert = useRef<HTMLDivElement>(null);
  const [operation, setOperation] = useState<API.OmsScaleOutOperation>();
  const [keepRegions, setKeepRegions] = useState<number[]>([]);
  const [changeRef, setChangeRef] = useState('');
  const [closePreview, setClosePreview] = useState<API.OmsScaleOutClosePreview>();
  const [closeVisible, setCloseVisible] = useState(false);
  const checkedSpec = useRef<{ requestId: string; spec: ReturnType<typeof buildSpec> }>();
  const [operationId, setOperationId] = useState<string | undefined>(() =>
    deployName ? new URLSearchParams(history.location.search).get('operation') || undefined : undefined,
  );
  const [lastSync, setLastSync] = useState<number>();
  const [refreshFailed, setRefreshFailed] = useState(false);
  const [manualRefreshing, setManualRefreshing] = useState(false);
  const pollTimer = useRef<ReturnType<typeof setTimeout>>();
  const rememberOperation = (name: string, id?: string) => {
    const query = new URLSearchParams({ deployment: name });
    if (id) query.set('operation', id);
    history.replace({ pathname: history.location.pathname, search: query.toString() });
  };
  const receiveOperation = (data: API.OmsScaleOutOperation) => {
    setRefreshFailed(false);
    setLastSync(Date.now());
    setOperation((current) => current?.operation_id === data.operation_id && current.revision > data.revision ? current : data);
  };

  const deploymentRes = useRequest(getOmsDeployments, {
    onSuccess: ({ success, data }) => {
      if (!operationId && !external && !imported && success && data?.items?.length) {
        setDeployName((current) =>
          data.items.some((item: DeploymentOption) => item.name === current) ? current : data.items[0].name);
      }
    },
    onError: (error: any) => errorHandler({ request: error?.request, response: error?.response, data: error?.data }),
  });

  const contextRes = useRequest(getOmsScaleOutContext, {
    manual: true,
    onSuccess: ({ success, data }, [name]) => {
      if (!success) return;
      setContext(data);
      setPrecheck(undefined);
      setClosePreview(undefined);
      setCloseVisible(false);
      setKeepRegions([]);
      setChangeRef('');
      const defaults = (data.regions ?? []).filter((region: API.OmsScaleOutRegion) => region.cm_is_default);
      setDrafts(defaults.length === 1 ? [createNodeDraft(defaults[0])] : []);
      setMode('add_nodes');
      const query = new URLSearchParams(history.location.search);
      const id = query.get('deployment') === name ? query.get('operation') : null;
      const next = id || data.operation_id;
      if (next !== operationId) setOperation(undefined);
      setOperationId(next);
      rememberOperation(name, next);
    },
    onError: (error: any) => errorHandler({ request: error?.request, response: error?.response, data: error?.data }),
  });

  const precheckRes = useRequest(precheckOmsScaleOut, {
    manual: true,
    onSuccess: ({ success, data, msg }, [, spec]) => {
      if (spec !== checkedSpec.current?.spec) return;
      if (success) setPrecheck(data);
      else setPrecheckError(msg || '');
    },
    onError: (error: Error & { response?: { data?: { detail?: unknown } } }, [, spec]) => {
      if (spec !== checkedSpec.current?.spec) return;
      const detail = error.response?.data?.detail;
      setPrecheckError(typeof detail === 'string' ? detail : '');
    },
  });

  const startRes = useRequest(startOmsScaleOut, {
    manual: true,
    onSuccess: ({ success, data }, [name]) => {
      if (success && data) {
        setOperationId(data.operation_id);
        receiveOperation(data);
        rememberOperation(name, data.operation_id);
        setPrecheck(undefined);
      }
    },
    onError: (error: any) => errorHandler({ request: error?.request, response: error?.response, data: error?.data }),
  });

  const operationRes = useRequest(getOmsScaleOutOperation, {
    manual: true,
    onSuccess: ({ success, data }, [, id]) => {
      if (success && data?.operation_id === id) receiveOperation(data);
      else setRefreshFailed(true);
    },
    onError: (error: any) => {
      setRefreshFailed(true);
      if (manualRefreshing) errorHandler({ request: error?.request, response: error?.response, data: error?.data });
    },
  });

  const resumeRes = useRequest(resumeOmsScaleOut, {
    manual: true,
    onSuccess: ({ success, data }) => {
      if (success && data) receiveOperation(data);
    },
    onError: (error: any) => errorHandler({ request: error?.request, response: error?.response, data: error?.data }),
  });

  const closePreviewRes = useRequest(previewOmsScaleOutClose, {
    manual: true,
    onSuccess: ({ success, data }) => {
      if (success && data) {
        setClosePreview(data);
        setCloseVisible(true);
      }
    },
    onError: (error: any) => errorHandler({ request: error?.request, response: error?.response, data: error?.data }),
  });

  const closeRes = useRequest(closeOmsScaleOut, {
    manual: true,
    onSuccess: ({ success, data }) => {
      if (success && data) {
        receiveOperation(data);
        setCloseVisible(false);
        setClosePreview(undefined);
      }
    },
    onError: (error: any) => errorHandler({ request: error?.request, response: error?.response, data: error?.data }),
  });

  useEffect(() => {
    if (deployName) contextRes.run(deployName).catch(() => {});
    return () => contextRes.cancel();
  }, [deployName]);

  const canConfigure = !external && Boolean(context?.can_start) && !operationId && !contextRes.loading;
  const endpointDrafts = drafts.filter((row) => row.cm_url !== undefined);
  const canPrecheck =
    canConfigure &&
    (mode === 'add_nodes'
      ? drafts.length > 0 && drafts.every((row) => row.ip.trim()) && endpointDrafts.every((row) => row.cm_url?.trim())
      : Boolean(newRegion.ip.trim() && newRegion.cm_location >= 0 && newRegion.cm_region && newRegion.cm_url && newRegion.drc_cm_heartbeat_db));

  const buildSpec = (requestId: string) => {
    const component = context?.component || 'oms-ce';
    const rows = mode === 'add_nodes' ? drafts : [newRegion];
    const nodeConfig = Object.fromEntries(rows.map((row) => [row.ip.trim(), {
      mount_path: row.mount_path.trim() || '/data/oms',
    }]));
    const operationData: Record<string, any> = { request_id: requestId, mode };
    const servers = mode === 'add_nodes'
      ? rows.map((row) => ({
        ip: row.ip.trim(), cm_location: row.cm_location,
        ...(row.cm_url && { cm_url: row.cm_url.trim() }),
      }))
      : [newRegion.ip.trim()];
    if (mode === 'add_region') {
      Object.assign(operationData, {
        cm_location: newRegion.cm_location,
        cm_region: newRegion.cm_region,
        cm_region_cn: newRegion.cm_region_cn || newRegion.cm_region,
        cm_url: newRegion.cm_url,
        drc_cm_heartbeat_db: newRegion.drc_cm_heartbeat_db,
      });
    }
    return { [component]: { servers, scale_out: operationData, ...nodeConfig } };
  };

  useEffect(() => {
    checkedSpec.current = undefined;
    setPrecheck(undefined);
    setPrecheckError(undefined);
  }, [drafts, newRegion, mode, deployName]);

  useEffect(() => {
    if (precheckError !== undefined) precheckAlert.current?.scrollIntoView({ block: 'center' });
  }, [precheckError]);

  const handlePrecheck = () => {
    if (!deployName) return;
    const requestId = uuid();
    const spec = buildSpec(requestId);
    setPrecheck(undefined);
    setPrecheckError(undefined);
    checkedSpec.current = { requestId, spec };
    // The request hook rejects after onError has displayed the failure.
    precheckRes.run(deployName, spec).catch(() => {});
  };

  const handleStart = () => {
    const checked = checkedSpec.current;
    if (!deployName || !precheck || !checked ||
        JSON.stringify(checked.spec) !== JSON.stringify(buildSpec(checked.requestId))) return;
    startRes.run(deployName, {
      check_id: checked.requestId,
      topology_version: precheck.topology_digest,
      spec: checked.spec,
    });
  };

  const refreshOperation = () => {
    if (deployName && operationId) {
      // The progress card keeps the last valid snapshot during retries.
      operationRes.run(deployName, operationId).catch(() => {});
    }
  };

  const handleRefresh = () => {
    if (!deployName || !operationId) return;
    clearTimeout(pollTimer.current);
    setManualRefreshing(true);
    if (!operationRes.loading) refreshOperation();
  };

  useLayoutEffect(() => {
    clearTimeout(pollTimer.current);
    if (operationId && typeof window !== 'undefined') window.scrollTo(0, 0);
    operationRes.reset();
    setLastSync(undefined);
    setRefreshFailed(false);
    setManualRefreshing(false);
    refreshOperation();
  }, [deployName, operationId]);

  const committing = operation?.commit_state === 'READY_TO_COMMIT';
  // On reload, retry even if the first request failed before we saw a snapshot.
  const polling = Boolean(deployName && operationId && (!operation || operation.status === 'RUNNING' || committing));
  useEffect(() => {
    if (operationRes.loading) return;
    setManualRefreshing(false);
    if (!polling) return;
    pollTimer.current = setTimeout(refreshOperation, POLL_SECONDS * 1000);
    return () => clearTimeout(pollTimer.current);
  }, [deployName, operationId, polling, operationRes.loading, lastSync, refreshFailed]);

  const chooseDeployment = (name?: string) => {
    checkedSpec.current = undefined;
    setPrecheck(undefined);
    setPrecheckError(undefined);
    setClosePreview(undefined);
    setCloseVisible(false);
    setNewRegion(newRegionDraft());
    setOperationId(undefined);
    setOperation(undefined);
    setContext(undefined);
    if (name) rememberOperation(name);
    else history.replace('/omsScaleOut');
    setDeployName(name);
  };
  const deployments: DeploymentOption[] = deploymentRes.data?.data?.items || [];
  const options = imported && !deployments.some(item => item.name === imported.name)
    ? [imported, ...deployments] : deployments;
  const switchingDisabled = deploymentRes.loading || contextRes.loading || startRes.loading ||
    resumeRes.loading || closeRes.loading || closePreviewRes.loading || takingOver;
  const visibleTopology = operation?.final_topology || context?.regions;
  const unavailableReason = formatScaleOutReason(context);
  const canResume = operation?.allowed_actions?.includes('resume');
  const canClose = operation?.allowed_actions?.includes('close');
  const terminal = operation?.commit_state === 'COMMITTED';

  const handleResume = () => {
    if (deployName && operation) resumeRes.run(deployName, operation.operation_id, operation.revision);
  };

  const handlePreviewClose = () => {
    if (deployName && operation) {
      closePreviewRes.run(deployName, operation.operation_id, {
        expected_revision: operation.revision,
        keep_regions: keepRegions,
      });
    }
  };

  const handleClose = () => {
    if (deployName && operation && closePreview && changeRef.trim()) {
      closeRes.run(deployName, operation.operation_id, {
        expected_revision: closePreview.revision,
        keep_regions: keepRegions,
        final_topology_digest: closePreview.final_topology_digest,
        change_ref: changeRef.trim(),
      });
    }
  };

  const currentStep = terminal ? 5 : operationId ? 4 : precheck ? 3 : context ? 2 : 1;
  const steps = stepTitles.map((title, index) => ({ key: stepKeys[index], title: t(title) }));

  const updateDraft = (location: number, field: 'ip' | 'mount_path' | 'cm_url', value: string) => {
    setDrafts((current) => current.map((row) =>
      row.cm_location === location ? { ...row, [field]: value } : row,
    ));
  };

  const draftColumns: ColumnsType<API.OmsScaleOutRegion> = [
    {
      title: t('Region'), dataIndex: 'cm_location', width: '19%',
      render: (_, region) => (
        <label htmlFor={`oms-region-${region.cm_location}`}>{formatRegion(region)}</label>
      ),
    },
    {
      title: t('ExistingNodes'), dataIndex: 'cm_nodes', width: '22%',
      render: (nodes: string[]) => nodes.join(', '),
    },
    {
      title: t('NewNodeIp'), width: '22%',
      render: (_, region) => {
        const draft = drafts.find((row) => row.cm_location === region.cm_location);
        return draft ? (
          <Input aria-label={`${formatRegion(region)} ${t('NewNodeIp')}`} value={draft.ip}
            placeholder="192.0.2.13"
            onChange={(event) => updateDraft(region.cm_location, 'ip', event.target.value)} />
        ) : '—';
      },
    },
    {
      title: t('DataDirectory'),
      render: (_, region) => {
        const draft = drafts.find((row) => row.cm_location === region.cm_location);
        return draft ? (
          <Input aria-label={`${formatRegion(region)} ${t('DataDirectory')}`} title={draft.mount_path} value={draft.mount_path}
            onChange={(event) => updateDraft(region.cm_location, 'mount_path', event.target.value)} />
        ) : '—';
      },
    },
  ];

  const formatOperationRegion = (location: number) => {
    const matches = (region: API.OmsScaleOutRegion) => region.cm_location === location;
    // baseline_topology includes new regions before the deployment is updated.
    return formatRegion(
      operation?.final_topology?.find(matches) ??
      operation?.baseline_topology?.find(matches) ??
      context?.regions.find(matches),
    );
  };

  const operationColumns: ColumnsType<OperationRow> = [
    { title: t('Region'), dataIndex: 'cm_location', width: 140, render: formatOperationRegion },
    { title: t('TargetMachine'), dataIndex: 'target_ip', width: 160 },
    { title: t('CurrentPhase'), dataIndex: 'phase', width: 140, render: (value) => labelFor(PHASE_LABELS, value) },
    { title: t('Result'), dataIndex: 'result', width: 110, render: (value) => labelFor(RESULT_LABELS, value) },
    { title: t('CloseDisposition'), dataIndex: 'disposition', render: (value) => labelFor(DISPOSITION_LABELS, value) },
    { title: t('SchedulingStatus'), dataIndex: 'scheduling', render: (value) => labelFor(SCHEDULING_LABELS, value) },
    {
      title: t('ErrorDetails'),
      dataIndex: 'error',
      render: (value) => value || '-',
    },
  ];

  const operationRows: OperationRow[] = (operation?.regions || []).map((row) => ({
    ...row,
    key: `${row.cm_location}-${row.target_ip}`,
  }));

  const retained = operationRows.filter(row => terminal && row.result === 'SUCCESS' && row.disposition !== 'DISCARDED');
  const missing = retained.filter(row => row.scheduling === 'NOT_READY');
  const unknown = retained.filter(row => row.scheduling === 'UNKNOWN');
  const schedulingWarning = missing.length > 0 || unknown.length > 0;

  const deploymentSelector = (
    <ProCard title={t('SelectDeployment')}>
      <div className={`${styles.modeRow} ${styles.sourceRow}`}>
        <span id="oms-source">{t('DeploymentSource')}</span>
        <Radio.Group aria-labelledby="oms-source" value={external} disabled={switchingDisabled}
          onChange={({ target }) => {
            setExternal(target.value);
            chooseDeployment(target.value ? undefined : options[0]?.name);
            if (!target.value) deploymentRes.refresh();
          }}>
          <Radio value={false}>{t('ObdDeployment')}</Radio>
          <Radio value={true}>{t('ExternalDeployment')}</Radio>
        </Radio.Group>
      </div>
      {external ? (
        <ScaleOutTakeover loading={takingOver} onLoading={setTakingOver}
          onSuccess={(name, version) => {
            setImported({ name, version, component: 'oms-ce' });
            setExternal(false);
            chooseDeployment(name);
            deploymentRes.refresh();
          }} />
      ) : (
        <>
          <Select
            aria-label={t('SelectDeployment')}
            className={styles.deploySelect}
            placeholder={t('SelectDeploymentPlaceholder')}
            value={deployName}
            loading={deploymentRes.loading}
            options={options.map(item => ({
              label: `${item.name} · ${item.component || 'oms-ce'} · ${item.version || '-'}`,
              value: item.name,
            }))}
            disabled={switchingDisabled}
            onChange={chooseDeployment}
          />
          {!operationId && imported && imported.name === deployName && (
            <Alert className={styles.alertContent} type="success" showIcon message={t('TakeoverSuccess')} />
          )}
        </>
      )}
      {unavailableReason && !operationId && (
        <Alert
          className={styles.alertContent}
          type="warning"
          showIcon
          message={unavailableReason}
        />
      )}
    </ProCard>
  );
  const topology = visibleTopology?.length ? (
    <ScaleOutTopology
      title={terminal ? t('FinalTopology') : t('CurrentTopology')}
      deployment={deployName || ''}
      component={terminal ? context?.component : undefined}
      version={operation?.final_topology_digest || context?.topology_version}
      regions={visibleTopology}
    />
  ) : null;

  return (
    <div className={styles.page}>
      <Steps currentStep={currentStep} showStepsKeys={stepKeys} stepsItems={steps} />
      <main className={styles.content} aria-label={formatScaleOutTitle()}>
        <Spin spinning={!operationId && (deploymentRes.loading || contextRes.loading)}>
          <div className={styles.cards}>
            {operationId && (
              <ProCard>
                <div className={styles.taskBar}>
                  <strong>{formatScaleOutTitle()} · {deployName}</strong>
                  <div className={styles.sync}>
                    {polling && !refreshFailed && <span>{t('AutoRefresh', { seconds: POLL_SECONDS })}</span>}
                    {lastSync && <span>{t('LastSync', { time: new Date(lastSync).toLocaleTimeString() })}</span>}
                    <Button loading={manualRefreshing} onClick={handleRefresh}>{t('RefreshStatus')}</Button>
                  </div>
                </div>
                {refreshFailed && (
                  <Alert type="warning" showIcon message={t(polling ? 'RefreshRetry' : 'RefreshFailed')}
                    description={deployName && context?.operation_id && context.operation_id !== operationId && (
                      <Button onClick={() => {
                        setOperation(undefined);
                        setOperationId(context.operation_id);
                        rememberOperation(deployName, context.operation_id);
                      }}>{t('ViewCurrentTask')}</Button>
                    )}
                  />
                )}
                {!operation && !refreshFailed && <Spin />}
                {operation && (
                  <>
                    <ScaleOutProgress operation={operation} stale={refreshFailed} schedulingWarning={schedulingWarning}
                      regionName={formatOperationRegion} />
                    {schedulingWarning && (
                      <Alert
                        type="warning"
                        showIcon
                        message={t(missing.length ? 'CommittedNotReady' : 'CommittedUnknown')}
                        description={missing.length
                          ? t('MissingHeartbeat', { ips: missing.map(row => row.target_ip).join(', ') })
                          : unknown.map(row => row.target_ip).join(', ')}
                      />
                    )}
                    <details className={styles.taskDetails}>
                      <summary>{t('TaskDetails')}</summary>
                      <Text copyable={{ text: operation.operation_id }}>
                        {t('Operation', { id: operation.operation_id })}
                      </Text>
                      <Descriptions column={2} size="small">
                        <Descriptions.Item label={t('Status')}>
                          {schedulingWarning && operation.status === 'SUCCESS'
                            ? <Tag color="warning">{t(missing.length ? 'SchedulingNotReady' : 'Unknown')}</Tag>
                            : committing ? t('ReadyToCommit') : statusTag(STATUS_LABELS, operation.status)}
                        </Descriptions.Item>
                        <Descriptions.Item label={t('Revision')}>{operation.revision}</Descriptions.Item>
                        <Descriptions.Item label={t('CommitStatus')}>{labelFor(COMMIT_LABELS, operation.commit_state)}</Descriptions.Item>
                        <Descriptions.Item label={t('Mode')}>{operation.mode === 'add_nodes' ? t('AddNodes') : t('AddRegion')}</Descriptions.Item>
                      </Descriptions>
                      <Table
                        className={styles.topologyTable}
                        rowKey="key"
                        pagination={false}
                        columns={operationColumns}
                        dataSource={operationRows}
                      />
                      {canResume && committing && (
                        <Space wrap>
                          <span>{t('CommitRecoveryHint')}</span>
                          <Button loading={resumeRes.loading} onClick={handleResume}>{t('RetryCommit')}</Button>
                        </Space>
                      )}
                    </details>
                    {((canResume && !committing) || canClose || terminal) && <Space className={styles.footerAction} wrap>
                      {canResume && !committing && <Button type="primary" loading={resumeRes.loading} onClick={handleResume}>{t('ResumeScaleOut')}</Button>}
                      {terminal && <Button onClick={() => {
                        if (!deployName) return;
                        rememberOperation(deployName);
                        setOperation(undefined);
                        setOperationId(undefined);
                        contextRes.run(deployName);
                      }}>{t('StartNewScaleOut')}</Button>}
                      {canClose && (
                        <>
                          <Checkbox.Group
                            value={keepRegions}
                            onChange={(values) => setKeepRegions(values as number[])}
                            options={operation.regions.filter((row) => row.result === 'SUCCESS').map((row) => ({
                              label: `${formatOperationRegion(row.cm_location)} · ${row.target_ip}`,
                              value: row.cm_location,
                            }))}
                          />
                          <Button
                            disabled={keepRegions.length !== operation.regions.filter((row) => row.result === 'SUCCESS').length}
                            loading={closePreviewRes.loading}
                            onClick={handlePreviewClose}
                          >{t('PreviewManualClose')}</Button>
                        </>
                      )}
                    </Space>}
                  </>
                )}
              </ProCard>
            )}

            {operationId ? (
              <>
                {terminal && topology}
                <details className={styles.contextDetails}>
                  <summary>{t('DeploymentDetails')}</summary>
                  {!terminal && topology}
                  {deploymentSelector}
                </details>
              </>
            ) : <>{deploymentSelector}{topology}</>}

            {canConfigure && (
              <ProCard title={t('ConfigureScaleOut')}>
                <div className={styles.modeRow}>
                  <span id="oms-scale-out-mode">{t('ScaleOutMode')}</span>
                  <Radio.Group aria-labelledby="oms-scale-out-mode" value={mode}
                    onChange={(event) => setMode(event.target.value)}>
                    <Radio value="add_nodes">{t('AddNodes')}</Radio>
                    <Radio value="add_region">{t('AddRegion')}</Radio>
                  </Radio.Group>
                </div>
                {mode === 'add_nodes' ? (
                  <>
                    <p className={styles.hint}>{t('AddNodesHint')}</p>
                    <Table
                      rowKey="cm_location"
                      size="small"
                      pagination={false}
                      tableLayout="fixed"
                      columns={draftColumns}
                      dataSource={context!.regions}
                      rowSelection={{
                        columnWidth: 44,
                        selectedRowKeys: drafts.map((row) => row.cm_location),
                        getCheckboxProps: (region) => ({ id: `oms-region-${region.cm_location}` }),
                        onChange: (keys) => setDrafts((current) => context!.regions
                          .filter((region) => keys.includes(region.cm_location))
                          .map((region) => current.find((row) => row.cm_location === region.cm_location)
                            || createNodeDraft(region))),
                      }}
                    />
                    {endpointDrafts.length > 0 && (
                      <>
                        <p className={styles.hint}>{t('SharedEndpointHint')}</p>
                        <div className={styles.regionFields}>
                          {endpointDrafts.map((row) => (
                            <label key={row.cm_location} className={styles.halfField}>
                              {formatRegion(context?.regions.find((region) => region.cm_location === row.cm_location))} {t('RegionEndpoint')}
                              <Input value={row.cm_url} placeholder="http://cm.example.com:8088"
                                onChange={(event) => updateDraft(row.cm_location, 'cm_url', event.target.value)} />
                            </label>
                          ))}
                        </div>
                      </>
                    )}
                  </>
                ) : (
                  <>
                    <p className={styles.hint}>{t('AddRegionHint')}</p>
                    <div className={styles.regionFields}>
                      <label>{t('RegionCode')}<Input type="number" min={0} max={127} value={newRegion.cm_location}
                        onChange={(event) => setNewRegion({ ...newRegion, cm_location: Number(event.target.value) })} /></label>
                      <label>{t('RegionIdentifier')}<Input value={newRegion.cm_region} placeholder={t('RegionIdentifierExample')}
                        onChange={(event) => setNewRegion({ ...newRegion, cm_region: event.target.value })} /></label>
                      <label>{t('DisplayName')}<Input value={newRegion.cm_region_cn} placeholder={t('DisplayNameExample')}
                        onChange={(event) => setNewRegion({ ...newRegion, cm_region_cn: event.target.value })} /></label>
                      <label className={styles.halfField}>{t('RegionEndpoint')}<Input value={newRegion.cm_url} placeholder="http://cm-bj.example.com:8088"
                        onChange={(event) => setNewRegion({ ...newRegion, cm_url: event.target.value })} /></label>
                      <label className={styles.halfField}>{t('HeartbeatDatabase')}<Input value={newRegion.drc_cm_heartbeat_db}
                        onChange={(event) => setNewRegion({ ...newRegion, drc_cm_heartbeat_db: event.target.value })} /></label>
                      <label>{t('FirstNodeIp')}<Input value={newRegion.ip} placeholder="192.0.2.13"
                        onChange={(event) => setNewRegion({ ...newRegion, ip: event.target.value })} /></label>
                      <label className={styles.pathField}>{t('DataDirectory')}<Input value={newRegion.mount_path} placeholder="/data/oms"
                        onChange={(event) => setNewRegion({ ...newRegion, mount_path: event.target.value })} /></label>
                    </div>
                  </>
                )}
              </ProCard>
            )}

            {precheckError !== undefined && (
              <div ref={precheckAlert}>
                <Alert type="error" showIcon message={t('PrecheckFailed')} description={precheckError} />
              </div>
            )}

            {precheck && (
              <ProCard title={t('PrecheckResults')}>
                <Descriptions column={2} size="small">
                  <Descriptions.Item label={t('Result')}>{statusTag(RESULT_LABELS, precheck.result)}</Descriptions.Item>
                  <Descriptions.Item label={t('TargetTopologyVersion')}>{precheck.topology_digest.slice(0, 12)}</Descriptions.Item>
                </Descriptions>
                <Table
                  className={styles.topologyTable}
                  rowKey={(row) => `${row.name}-${row.cm_location || 'global'}-${row.target_ip || ''}`}
                  size="small"
                  pagination={false}
                  dataSource={precheck.checks}
                  columns={[
                    { title: t('Region'), dataIndex: 'cm_location', width: 140, render: (_: any, row: API.OmsScaleOutCheck) => (row.cm_location === null || row.cm_location === undefined ? t('Global') : formatRegion(precheck.target_topology.find((region) => region.cm_location === row.cm_location))) },
                    { title: t('Check'), dataIndex: 'name', width: 200, render: (value) => labelFor(CHECK_LABELS, value) },
                    { title: t('TargetMachine'), dataIndex: 'target_ip', width: 160, render: (value) => value || '-' },
                    { title: t('Result'), dataIndex: 'result', width: 110, render: (value) => statusTag(RESULT_LABELS, value) },
                    { title: t('Details'), dataIndex: 'message', render: (_, check) => formatPrecheckDetails(check) },
                  ] as ColumnsType<API.OmsScaleOutCheck>}
                />
              </ProCard>
            )}

            {!operationId && !external && !deploymentRes.loading && !contextRes.loading && !context?.regions?.length && (
              <ProCard>
                <Empty imageStyle={{ height: 48 }} description={t('NoEligibleDeployment')} />
              </ProCard>
            )}
          </div>
        </Spin>
      </main>

      <CustomFooter>
        <Button disabled={takingOver} onClick={() => history.push('/guide')}>{t('Back')}</Button>
        {!operationId && (
          <>
            <Button
              type={precheck?.result === 'SUCCESS' ? 'default' : 'primary'}
              disabled={!canPrecheck}
              loading={precheckRes.loading}
              onClick={handlePrecheck}
            >
              {t('RunPrecheck')}
            </Button>
            <Button
              type={precheck?.result === 'SUCCESS' ? 'primary' : 'default'}
              disabled={!precheck || precheck.result !== 'SUCCESS' || !canConfigure}
              loading={startRes.loading}
              onClick={handleStart}
            >
              {t('StartScaleOut')}
            </Button>
          </>
        )}
      </CustomFooter>

      <Modal
        title={t('ConfirmManualClose')}
        visible={closeVisible}
        confirmLoading={closeRes.loading}
        okButtonProps={{ disabled: !changeRef.trim() }}
        onOk={handleClose}
        onCancel={() => setCloseVisible(false)}
      >
        {closePreview ? (
          <Space direction="vertical" className={styles.modalContent}>
            <Alert
              type="warning"
              showIcon
              message={t('CloseWarning')}
            />
            <Table
              rowKey="cm_location"
              size="small"
              pagination={false}
              dataSource={closePreview.final_topology}
              columns={[
                { title: t('Region'), dataIndex: 'cm_location', render: (_: any, row: API.OmsScaleOutRegion) => formatRegion(row) },
                { title: t('FinalMembers'), dataIndex: 'cm_nodes', render: (value: string[]) => value.join(', ') },
                { title: t('Endpoint'), dataIndex: 'cm_url' },
              ] as ColumnsType<API.OmsScaleOutRegion>}
            />
            <Input
              value={changeRef}
              placeholder={t('ChangeReference')}
              onChange={(event) => setChangeRef(event.target.value)}
            />
            <Text type="secondary">{t('FinalTopologyDigest', { digest: closePreview.final_topology_digest })}</Text>
          </Space>
        ) : null}
      </Modal>
    </div>
  );
}
