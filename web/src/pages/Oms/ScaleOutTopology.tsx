import { ProCard } from '@ant-design/pro-components';
import { getLocale } from '@umijs/max';
import { Table, Tabs, Tooltip } from 'antd';
import type { ColumnsType } from 'antd/es/table';
import { useMemo } from 'react';
import TopologyGraph from '../Obdeploy/TopoComponent/TopologyGraph';
import type { ConfigTopoNode } from '../Obdeploy/TopoComponent/configDataHelper';
import tabStyles from '../Obdeploy/TopoCheck.less';
import enStyles from '../Obdeploy/indexEn.less';
import zhStyles from '../Obdeploy/indexZh.less';
import styles from './ScaleOut.less';
import { formatRegion, formatScaleOutMessage as t, getScaleOutIntl } from './scaleOutI18n';

const obStyles = getLocale() === 'zh-CN' ? zhStyles : enStyles;

function cellText(value: string) {
  return (
    <Tooltip title={value} placement="topLeft">
      <div className="ellipsis">{value}</div>
    </Tooltip>
  );
}

const columns: ColumnsType<API.OmsScaleOutRegion> = [
  {
    title: t('RegionName'), dataIndex: 'cm_location', width: '21%',
    render: (_, region) => cellText(formatRegion(region)),
  },
  { title: t('OmsNodes'), dataIndex: 'cm_nodes', width: '24%', render: (ips: string[]) => cellText(ips.join(', ')) },
  { title: t('RegionEndpoint'), dataIndex: 'cm_url', width: '34%', render: cellText },
  { title: t('HeartbeatDatabase'), dataIndex: 'drc_cm_heartbeat_db', render: cellText },
];

export default function ScaleOutTopology({ title, deployment, component, version, regions }: {
  title: string;
  deployment: string;
  component?: string;
  version?: string;
  regions: API.OmsScaleOutRegion[];
}) {
  const graphData = useMemo<ConfigTopoNode>(() => ({
    id: 'oms', type: 'cluster', label: 'OMS', clusterName: deployment,
    children: regions.map(region => ({
      id: `region-${region.cm_location}`, type: 'zone',
      label: t('RegionWithNodeCount', {
        name: region.cm_region_cn || region.cm_region,
        count: region.cm_nodes.length,
      }),
      tooltipInfo: {
        [t('Region')]: region.cm_region_cn || region.cm_region,
        [t('Nodes')]: region.cm_nodes.join(', '),
      },
      zoneName: region.cm_region, zoneIp: region.cm_nodes.join(','),
    })),
  }), [deployment, regions]);

  const details = (
    <div className={styles.topologyDetails}>
      {component && (
        <ProCard className={obStyles.infoSubCard} split="vertical">
          <ProCard colSpan={6} title={t('Component')}>{component}</ProCard>
          <ProCard title={t('TopologyVersion')}>{version?.slice(0, 12)}</ProCard>
        </ProCard>
      )}
      <ProCard className={obStyles.infoSubCard} bordered bodyStyle={{ padding: 0 }}>
        <Table
          className="ob-table"
          columns={columns}
          dataSource={regions}
          rowKey="cm_location"
          tableLayout="fixed"
          scroll={{ y: 300 }}
          pagination={false}
        />
      </ProCard>
    </div>
  );

  return (
    <ProCard title={title} className={obStyles.pageCard}>
      {regions.length > 1 ? (
        <Tabs
          className={tabStyles.topoCheckTabs}
          destroyInactiveTabPane
          items={[
            { key: 'config', label: t('Configuration'), children: details },
            {
              key: 'graph',
              label: t('TopologyGraph'),
              children: <TopologyGraph data={graphData} embedded messageIntl={getScaleOutIntl()} />,
            },
          ]}
        />
      ) : details}
    </ProCard>
  );
}
