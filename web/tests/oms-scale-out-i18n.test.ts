import en from '@/i18n/strings/en-US.json';
import zh from '@/i18n/strings/zh-CN.json';
import {
  formatPrecheckDetails,
  formatRegion,
  formatScaleOutMessage,
  formatScaleOutReason,
} from '@/pages/Oms/scaleOutI18n';
let mockLocale = 'zh-CN';
jest.mock('@umijs/max', () => ({
  getLocale: () => mockLocale,
  history: { location: { search: '' } },
  useModel: () => ({}),
}));
jest.mock('ahooks', () => ({ useRequest: () => ({}) }));
jest.mock('@/services/ob-deploy-web/oms', () => ({}));
jest.mock('@/services/ob-deploy-web/omsScaleOut', () => ({}));
jest.mock('@/utils/encrypt', () => ({}));
jest.mock('@/utils', () => ({}));
jest.mock('@/component/CustomFooter', () => 'footer');
jest.mock('@/component/Steps', () => ({ stepsItems }) => {
  const { createElement } = require('react');
  return createElement('div', null, stepsItems.map(({ title }) => title).join(' / '));
});
jest.mock('@/pages/Obdeploy/TopoComponent/TopologyGraph', () => () => null);
jest.mock('@ant-design/pro-components', () => ({
  ProCard: ({ title, children }) => {
    const { createElement } = require('react');
    return createElement('section', null, title, children);
  },
}));
jest.mock('antd', () => {
  const { createElement } = require('react');
  return {
    Radio: Object.assign(({ children }) => children, { Group: ({ children }) => children }),
    Button: ({ children }) => createElement('button', null, children),
    Empty: ({ description }) => createElement('div', null, description),
    Modal: () => null,
    Select: ({ placeholder }) => createElement('input', { placeholder }),
    Spin: ({ children }) => children,
    Table: ({ columns }) => createElement('div', null, columns.map(({ title }) => title).join(' / ')),
    Typography: {},
  };
});

const context = { component: 'oms-ce', topology_version: 'version', regions: [] };
const region = { cm_region: 'hz', cm_region_cn: 'Hangzhou', cm_location: 0, cm_is_default: true, cm_url: '', cm_nodes: [] };

test('both locales contain the same OMS scale-out messages', () => {
  const scaleOutKeys = (messages: Record<string, string>) =>
    Object.keys(messages).filter((key) => key.startsWith('OBD.pages.Oms.ScaleOut.')).sort();
  expect(scaleOutKeys(en)).toEqual(scaleOutKeys(zh));
  expect(scaleOutKeys(en)).toContain('OBD.pages.Oms.ScaleOut.ConfigureScaleOut');
});

test.each([
  {
    locale: 'en-US',
    target: 'Configure Scale-Out Target',
    steps: 'Select Deployment / Configure Target / Review Precheck / Run Scale-Out / View Results',
    topologyColumns: 'Region Name / OMS Nodes / Region Endpoint / Heartbeat Database',
    defaultRegion: 'Hangzhou (0, default)',
    nodeCount: 'Hangzhou (1 node)',
    pending: 'Scale-out task task-1 is in progress.',
    precheck: 'Exactly one default region is required.',
    remoteMetaDb: 'Configure a MetaDB address reachable from the new OMS nodes.',
    metaDbError: 'MetaDB is unreachable: Connection timed out',
  },
  {
    locale: 'zh-CN',
    target: '配置扩容目标',
    steps: '选择部署 / 配置目标 / 预检确认 / 执行扩容 / 查看结果',
    topologyColumns: '地域名称 / OMS 节点 / 地域入口 / 心跳库',
    defaultRegion: 'Hangzhou（0，默认）',
    nodeCount: 'Hangzhou（1 个节点）',
    pending: '扩容任务 task-1 正在处理。',
    precheck: '必须且只能有一个默认地域。',
    remoteMetaDb: '请配置新 OMS 节点可以访问的 MetaDB 地址。',
    metaDbError: '无法连接 MetaDB：Connection timed out',
  },
])('renders and formats scale-out text in $locale', ({
  locale, steps, topologyColumns, target, defaultRegion, nodeCount, pending, precheck, remoteMetaDb, metaDbError,
}) => {
  mockLocale = locale;
  jest.isolateModules(() => {
    // Keep the renderer and the components on the same React instance.
    const { createElement } = require('react');
    const { renderToStaticMarkup } = require('react-dom/server');
    const ScaleOut = require('@/pages/Oms/ScaleOut').default;
    const Topology = require('@/pages/Oms/ScaleOutTopology').default;
    expect(renderToStaticMarkup(createElement(ScaleOut))).toContain(steps);
    const current = renderToStaticMarkup(createElement(Topology, {
      title: 'Topology', deployment: 'demo', regions: [region],
    }));
    expect(current).toContain(topologyColumns);
    expect(current).not.toContain(formatScaleOutMessage('Component'));
    expect(current).not.toContain(formatScaleOutMessage('TopologyVersion'));
  });
  expect(formatScaleOutMessage('ConfigureScaleOut')).toBe(target);
  expect(formatRegion(region)).toBe(defaultRegion);
  expect(formatScaleOutMessage('RegionWithNodeCount', { name: 'Hangzhou', count: 1 })).toBe(nodeCount);
  expect(formatScaleOutReason({ ...context, reason_code: 'OPERATION_PENDING', operation_id: 'task-1' })).toBe(pending);
  expect(formatPrecheckDetails({ name: 'default_region', result: 'PASSED' })).toBe(precheck);
  expect(formatPrecheckDetails({
    name: 'metadb', result: 'FAILED', message_code: 'METADB_REMOTE_ADDRESS_REQUIRED',
  })).toBe(remoteMetaDb);
  expect(formatPrecheckDetails({
    name: 'metadb', result: 'FAILED', detail: 'Connection timed out',
  })).toBe(metaDbError);
});

test.each([
  ['zh-CN', '来源主机授权', '目标节点上的 OMS 镜像'],
  ['en-US', 'host grants', 'OMS image on the target'],
])('explains target MetaDB failures in %s', (locale, grants, probe) => {
  mockLocale = locale;
  const check: API.OmsScaleOutCheck = { name: 'metadb', result: 'FAILED' };
  const login = formatPrecheckDetails({ ...check, message_code: 'METADB_TARGET_MYSQL_ERROR', detail: 'MySQL 1130' });
  expect(login).toContain('MySQL 1130');
  expect(login).toContain(grants);
  expect(formatPrecheckDetails({ ...check, message_code: 'METADB_TARGET_PROBE_FAILED' })).toContain(probe);
});

test('retains raw details from older or newer API responses', () => {
  expect(formatScaleOutReason({ ...context, reason: 'Legacy reason' })).toBe('Legacy reason');
  expect(formatScaleOutReason({ ...context, reason_code: 'FUTURE_REASON', reason: 'Custom reason' })).toBe('Custom reason');
  expect(formatPrecheckDetails({ name: 'metadb', result: 'FAILED', message: 'Connection timed out' })).toBe('Connection timed out');
  expect(formatPrecheckDetails({ name: 'future_check', result: 'FAILED', message: 'Custom diagnostic' })).toBe('Custom diagnostic');
});

test.each([
  ['zh-CN', '无法访问', '可访问', '地址无效'],
  ['en-US', 'Cannot reach', 'reachable', 'Invalid'],
])('identifies the InfluxDB endpoint in %s', (locale, failed, passed, invalid) => {
  mockLocale = locale;
  const check: API.OmsScaleOutCheck = { name: 'influxdb', result: 'FAILED', detail: 'metrics.example:8086' };
  expect(formatPrecheckDetails(check)).toContain(failed);
  expect(formatPrecheckDetails(check)).toContain('metrics.example:8086');
  expect(formatPrecheckDetails({ ...check, result: 'PASSED' })).toContain(passed);
  expect(formatPrecheckDetails({ ...check, message_code: 'INFLUXDB_INVALID_ADDRESS' })).toContain(invalid);
});

test.each([
  ['zh-CN', '容器名可用。', '容器名 oms.demo-1 已被占用。', 'Docker 访问权限'],
  ['en-US', 'The container name is available.', 'The container name oms.demo-1 is already in use.', 'Docker permissions'],
])('explains container name checks in %s', (locale, available, occupied, probe) => {
  mockLocale = locale;
  const check: API.OmsScaleOutCheck = { name: 'container', result: 'FAILED' };
  expect(formatPrecheckDetails({ ...check, result: 'PASSED' })).toBe(available);
  expect(formatPrecheckDetails({
    ...check, message_code: 'CONTAINER_NAME_OCCUPIED', detail: 'oms.demo-1',
  })).toBe(occupied);
  expect(formatPrecheckDetails({ ...check, message_code: 'CONTAINER_PROBE_FAILED' })).toContain(probe);
});

test.each([
  ['zh-CN', '地址无效', '无法访问', 'TCP 端口'],
  ['en-US', 'valid HTTP', 'Cannot reach', 'TCP port'],
])('distinguishes invalid, unreachable and listening CM endpoints in %s', (locale, invalid, unreachable, listening) => {
  mockLocale = locale;
  const check: API.OmsScaleOutCheck = { name: 'region_endpoint', result: 'FAILED' };
  expect(formatPrecheckDetails({ ...check, message_code: 'CM_URL_INVALID' })).toContain(invalid);
  const detail = 'https://cm.example.com:8088';
  const failure = formatPrecheckDetails({ ...check, message_code: 'CM_URL_UNREACHABLE', detail });
  expect(failure).toContain(unreachable);
  expect(failure).toContain(detail);
  expect(formatPrecheckDetails({
    ...check, result: 'PASSED', message_code: 'CM_PORT_REACHABLE', detail,
  })).toContain(listening);
});

test.each(['zh-CN', 'en-US'])('explains heartbeat database privileges in %s', (locale) => {
  mockLocale = locale;
  const check = { name: 'heartbeat_db', result: 'FAILED' as const, detail: 'hb_east' };
  const denied = formatPrecheckDetails({ ...check, message_code: 'HEARTBEAT_CREATE_DENIED' });
  expect(denied).toContain('hb_east');
  expect(denied).toContain('CREATE');
  const missing = formatPrecheckDetails({
    ...check, message_code: 'HEARTBEAT_PRIVILEGES_MISSING', detail: 'hb_east (UPDATE, DELETE)',
  });
  expect(missing).toContain('hb_east (UPDATE, DELETE)');
  expect(missing).toContain(locale === 'zh-CN' ? '缺少' : 'Missing');
  expect(formatPrecheckDetails(check)).toBe(formatScaleOutMessage('HeartbeatDatabaseCheckMessage'));
});

test.each([
  ['zh-CN', '缺少匹配的 OMS 镜像', '拒绝访问'],
  ['en-US', 'missing a matching OMS image', 'denied access'],
])('distinguishes missing images and InfluxDB authorization failures in %s', (locale, missing, denied) => {
  mockLocale = locale;
  const image = formatPrecheckDetails({
    name: 'metadb', result: 'FAILED', message_code: 'METADB_TARGET_IMAGE_MISSING', detail: 'oms-ce:4.2.16',
  });
  expect(image).toContain(missing);
  expect(image).toContain('oms-ce:4.2.16');
  const auth = formatPrecheckDetails({
    name: 'influxdb', result: 'FAILED', message_code: 'INFLUXDB_AUTH_FAILED', detail: 'metrics.example:8086',
  });
  expect(auth).toContain(denied);
  expect(auth).toContain('metrics.example:8086');
});
