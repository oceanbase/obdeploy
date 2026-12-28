import { act, create } from 'react-test-renderer';
import { getOmsDeployments } from '@/services/ob-deploy-web/oms';
import ScaleOut from '@/pages/Oms/ScaleOut';
import { errorHandler } from '@/utils';
import { getOmsScaleOutContext, getOmsScaleOutOperation, precheckOmsScaleOut } from '@/services/ob-deploy-web/omsScaleOut';

jest.mock('@umijs/max', () => ({
  history: { location: { search: '?deployment=demo' }, replace: jest.fn() },
  getLocale: () => 'zh-CN',
  useModel: () => ({}),
}));
jest.mock('@/services/ob-deploy-web/omsScaleOut');
jest.mock('@/services/ob-deploy-web/oms', () => ({
  getOmsDeployments: jest.fn(async () => ({ success: true, data: { items: [{ name: 'demo' }] } })),
}));
jest.mock('@/utils/encrypt', () => ({}));
jest.mock('@/utils', () => ({ errorHandler: jest.fn() }));
jest.mock('@/pages/Oms/ScaleOutTakeover', () => 'takeover');
jest.mock('@/pages/Oms/ScaleOutTopology', () => () => null);
jest.mock('@/component/CustomFooter', () => 'footer');
jest.mock('@/component/Steps', () => () => null);
jest.mock('@ant-design/pro-components', () => ({ ProCard: 'section' }));
jest.mock('antd', () => ({
  Alert: 'alert', Button: 'button', Descriptions: Object.assign(({ children }) => children, { Item: 'item' }), Space: 'div',
  Empty: 'empty', Input: 'input', Modal: () => null, Radio: Object.assign(() => null, { Group: 'group' }),
  Select: 'select', Checkbox: { Group: 'fieldset' }, Spin: 'div', Table: 'table', Tag: 'tag', Typography: { Text: 'span' },
}));

const region = { cm_location: 1, cm_region: 'hz', cm_nodes: ['192.0.2.1'] };
const detail = 'bad request, exception: 192.0.2.1 already belongs to the deployment.';
const precheck = jest.mocked(precheckOmsScaleOut);

describe('OMS scale-out region selection', () => {
  const primary = { cm_location: 0, cm_region: 'bj', cm_nodes: ['192.0.2.4'], cm_is_default: true };
  let page: import('react-test-renderer').ReactTestRenderer;
  const table = () => page.root.findByType('table');
  const selection = () => table().props.rowSelection;
  const input = (row: typeof region, column: number) => table().props.columns[column].render(undefined, row).props;
  const run = () => page.root.findAllByType('button').find(b => b.props.children === '运行预检')!;
  const context = (regions: (typeof region & { cm_is_default?: boolean | string })[]) => {
    jest.mocked(getOmsScaleOutContext).mockResolvedValueOnce({
      success: true, data: { can_start: true, component: 'oms-ce', regions },
    });
  };
  afterEach(() => { act(() => page.unmount()); });

  it('keeps an existing node IP as the endpoint and allows editing it for that region', async () => {
    const single = { ...primary, cm_url: 'http://192.0.2.4:8088' };
    const multiple = { ...region, cm_nodes: ['192.0.2.1', '192.0.2.5'], cm_url: 'http://hz.example.com:8088' };
    context([single, multiple]);
    await act(async () => { page = create(<ScaleOut />); });
    act(() => selection().onChange([0, 1]));
    act(() => input(single, 2).onChange({ target: { value: '192.0.2.2' } }));
    act(() => input(multiple, 2).onChange({ target: { value: '192.0.2.3' } }));
    const endpoint = page.root.findByProps({ placeholder: 'http://cm.example.com:8088' });
    expect(endpoint.props.value).toBe(single.cm_url);
    expect(run().props.disabled).toBe(false);
    act(() => endpoint.props.onChange({ target: { value: '' } }));
    expect(run().props.disabled).toBe(true);
    act(() => endpoint.props.onChange({ target: { value: ' http://bj.example.com:8088 ' } }));
    expect(run().props.disabled).toBe(false);
    precheck.mockResolvedValueOnce({ success: false });
    await act(async () => { run().props.onClick(); });
    expect(precheck).toHaveBeenLastCalledWith('demo', {
      'oms-ce': expect.objectContaining({ servers: [
        { cm_location: 0, ip: '192.0.2.2', cm_url: 'http://bj.example.com:8088' },
        { cm_location: 1, ip: '192.0.2.3' },
      ] }),
    });
    act(() => selection().onChange([1]));
    expect(page.root.findAllByProps({ placeholder: 'http://cm.example.com:8088' })).toHaveLength(0);
  });

  it('prefills an existing VIP for a single node', async () => {
    const single = { ...primary, cm_url: 'http://192.0.2.100:8088' };
    context([single]);
    await act(async () => { page = create(<ScaleOut />); });
    expect(page.root.findByProps({ placeholder: 'http://cm.example.com:8088' }).props.value).toBe(single.cm_url);
  });

  it('preselects the default by flag and submits only the user-selected regions', async () => {
    context([region, primary]);
    await act(async () => { page = create(<ScaleOut />); });
    expect(selection().selectedRowKeys).toEqual([0]);
    expect(input(primary, 2).value).toBe('');
    expect(input(primary, 3).value).toBe('/data/oms');
    expect(run().props.disabled).toBe(true);

    act(() => input(primary, 2).onChange({ target: { value: '192.0.2.2' } }));
    expect(run().props.disabled).toBe(false);
    act(() => selection().onChange([0, 1]));
    expect(input(primary, 2).value).toBe('192.0.2.2');
    expect(run().props.disabled).toBe(true);
    act(() => input(region, 2).onChange({ target: { value: '192.0.2.3' } }));
    act(() => selection().onChange([1]));
    expect(selection().selectedRowKeys).toEqual([1]);
    expect(run().props.disabled).toBe(false);
    precheck.mockResolvedValueOnce({ success: false });
    await act(async () => { run().props.onClick(); });
    expect(precheck).toHaveBeenLastCalledWith('demo', {
      'oms-ce': expect.objectContaining({ servers: [{ cm_location: 1, ip: '192.0.2.3' }] }),
    });
  });

  it('clears the previous configuration and selects the imported deployment', async () => {
    context([primary]);
    await act(async () => { page = create(<ScaleOut />); });
    act(() => input(primary, 2).onChange({ target: { value: '192.0.2.2' } }));
    const source = page.root.findByProps({ 'aria-labelledby': 'oms-source' });
    await act(async () => { source.props.onChange({ target: { value: true } }); });
    expect(page.root.findAllByType('table')).toHaveLength(0);
    expect(run().props.disabled).toBe(true);
    context([primary]);
    await act(async () => { page.root.findByType('takeover').props.onSuccess('imported', '4.2.15-ce'); });
    expect(page.root.findByType('select').props.value).toBe('imported');
    expect(getOmsScaleOutContext).toHaveBeenLastCalledWith('imported');
    expect(input(primary, 2).value).toBe('');
  });

  it('reloads managed deployments after a takeover response is lost', async () => {
    context([primary]);
    await act(async () => { page = create(<ScaleOut />); });
    const source = page.root.findByProps({ 'aria-labelledby': 'oms-source' });
    await act(async () => { source.props.onChange({ target: { value: true } }); });
    jest.mocked(getOmsDeployments).mockResolvedValueOnce({
      success: true, data: { items: [{ name: 'demo' }, { name: 'recovered' }] },
    });
    context([primary]);
    await act(async () => { source.props.onChange({ target: { value: false } }); });
    expect(page.root.findByType('select').props.options.map(item => item.value)).toContain('recovered');
  });

  it('respects clearing the selection and resets it for a different deployment', async () => {
    context([primary]);
    await act(async () => { page = create(<ScaleOut />); });
    expect(selection().selectedRowKeys).toEqual([0]);
    act(() => selection().onChange([]));
    expect(selection().selectedRowKeys).toEqual([]);
    expect(run().props.disabled).toBe(true);
    context([{ ...region, cm_is_default: true }]);
    await act(async () => { page.root.findByType('select').props.onChange('other'); });
    expect(selection().selectedRowKeys).toEqual([1]);
  });

  it('matches the default label for a legacy YAML flag', async () => {
    context([region, { ...primary, cm_is_default: 'true' }]);
    await act(async () => { page = create(<ScaleOut />); });
    expect(selection().selectedRowKeys).toEqual([0]);
  });

  it('keeps the empty state when the deployment has no topology', async () => {
    jest.mocked(getOmsScaleOutContext).mockResolvedValueOnce({
      success: true, data: { can_start: false, component: 'oms-ce', regions: null },
    });
    await act(async () => { page = create(<ScaleOut />); });
    expect(page.root.findByProps({ description: '请选择支持扩容的 OMS Docker 部署' })).toBeDefined();
    expect(run().props.disabled).toBe(true);
  });

  it('leaves the selection empty without a unique default', async () => {
    context([region]);
    await act(async () => { page = create(<ScaleOut />); });
    expect(selection().selectedRowKeys).toEqual([]);
    context([primary, { ...region, cm_is_default: true }]);
    await act(async () => { page.root.findByType('select').props.onChange('other'); });
    expect(selection().selectedRowKeys).toEqual([]);
  });
});

describe('OMS scale-out precheck feedback', () => {
  let page: import('react-test-renderer').ReactTestRenderer;
  const button = (label: string) => page.root.findAllByType('button').find(b => b.props.children === label)!;
  const table = () => page.root.findByType('table');
  const editIp = (value: string) => act(() => {
    const input = table().props.columns[2].render(undefined, region);
    input.props.onChange({ target: { value } });
  });
  const run = () => act(async () => { button('运行预检').props.onClick(); });
  const alerts = () => page.root.findAll(node => node.type === 'alert');

  beforeEach(async () => {
    jest.mocked(getOmsScaleOutContext).mockResolvedValue({
      success: true, data: { can_start: true, component: 'oms-ce', regions: [region] },
    });
    precheck.mockReset();
    await act(async () => { page = create(<ScaleOut />); });
    act(() => table().props.rowSelection.onChange([region.cm_location]));
    editIp(region.cm_nodes[0]);
  });
  afterEach(() => { act(() => page.unmount()); });

  it('shows the rejected IP, clears the error on edit, and allows a successful retry', async () => {
    precheck.mockRejectedValueOnce({ response: { status: 400, data: { detail } } });
    await run();
    expect(alerts()[0].props).toMatchObject({ type: 'error', message: '预检失败', description: detail });
    expect(button('开始扩容').props.disabled).toBe(true);

    editIp('192.0.2.2');
    expect(alerts()).toHaveLength(0);
    precheck.mockResolvedValueOnce({ success: true, data: { result: 'SUCCESS', checks: [], topology_digest: 'abcdef' } });
    await run();
    expect(button('开始扩容').props.disabled).toBe(false);
  });

  it.each([
    ['heartbeat_db', 'HEARTBEAT_PRIVILEGES_MISSING', 'hb_east (UPDATE)', '独立心跳库', 'OMS 账号缺少心跳库权限：hb_east (UPDATE)'],
    ['directory', 'DIRECTORY_NOT_EMPTY', '/data/oms', '数据目录', '数据目录 /data/oms 非空'],
    ['influxdb', 'INFLUXDB_TARGET_PROBE_FAILED', 'metrics.example:8086', 'InfluxDB 连通性', '无法访问 InfluxDB（metrics.example:8086）'],
  ])('shows the %s failure and blocks start until precheck passes', async (name, code, detail, label, message) => {
    editIp('192.0.2.2');
    const check = {
      name, result: 'FAILED', target_ip: '192.0.2.2', cm_location: 1, message_code: code, detail,
    };
    const checks = [{ name: 'heartbeat_db', result: 'PASSED' }, check];
    precheck.mockResolvedValueOnce({
      success: true, data: { result: 'FAILED', checks, topology_digest: 'abcdef' },
    });
    await run();
    const results = page.root.findAllByType('table').find(t => t.props.dataSource.includes(check))!;
    const render = (field: string) => results.props.columns.find(c => c.dataIndex === field).render;
    expect(render('name')(check.name)).toBe(label);
    expect(render('target_ip')(check.target_ip)).toBe('192.0.2.2');
    expect(render('message')(undefined, check)).toContain(message);
    expect(button('开始扩容').props.disabled).toBe(true);

    precheck.mockResolvedValueOnce({ success: true, data: { result: 'SUCCESS', checks: [], topology_digest: 'abcdef' } });
    await run();
    expect(button('开始扩容').props.disabled).toBe(false);
  });

  it('replaces a previous failure on retry without editing the target', async () => {
    precheck.mockResolvedValueOnce({ success: false, msg: 'Deployment unavailable' });
    await run();
    expect(alerts()[0].props.description).toBe('Deployment unavailable');

    let resolve: (result: API.OBResponse) => void;
    precheck.mockReturnValueOnce(new Promise(done => { resolve = done; }));
    await run();
    expect(alerts()).toHaveLength(0);
    expect(button('开始扩容').props.disabled).toBe(true);
    await act(async () => { resolve({ success: false }); });
    expect(alerts()[0].props.message).toBe('预检失败');
  });

  it('ignores errors for edited targets and shows a fallback for a network failure', async () => {
    let reject: (error: Error) => void;
    precheck.mockReturnValueOnce(new Promise((_, fail) => { reject = fail; }));
    await run();
    editIp('192.0.2.2');
    await act(async () => { reject(new Error('outdated request')); });
    expect(alerts()).toHaveLength(0);

    precheck.mockRejectedValueOnce(new Error('Network Error'));
    await run();
    expect(alerts()[0].props.message).toBe('预检失败');
    expect(button('开始扩容').props.disabled).toBe(true);
  });
});

test('a committed topology warns only for missing heartbeats and can be refreshed', async () => {
  const operation = (scheduling: string) => ({
    success: true,
    data: {
      operation_id: 'op', revision: 3, status: 'SUCCESS', commit_state: 'COMMITTED', mode: 'add_nodes',
      regions: [
        { cm_location: 1, target_ip: '192.0.2.2', result: 'SUCCESS', scheduling },
        { cm_location: 2, target_ip: '192.0.2.3', result: 'SUCCESS', scheduling: 'READY' },
      ],
    },
  });
  jest.mocked(getOmsScaleOutContext).mockResolvedValue({
    success: true, data: { component: 'oms-ce', regions: [region], operation_id: 'op' },
  });
  jest.mocked(getOmsScaleOutOperation)
    .mockResolvedValueOnce(operation('NOT_READY'))
    .mockResolvedValueOnce(operation('UNKNOWN'))
    .mockResolvedValueOnce(operation('READY'));
  let page: import('react-test-renderer').ReactTestRenderer;
  await act(async () => { page = create(<ScaleOut />); });
  const alerts = () => page.root.findAll(node => node.type === 'alert' && node.props.type === 'warning');
  const refresh = () => act(async () => {
    page.root.findAllByType('button').find(b => b.props.children === '刷新状态')!.props.onClick();
  });
  expect(alerts()[0].props).toMatchObject({
    message: '拓扑已提交，新增节点调度未就绪', description: '以下节点最近 5 分钟无调度心跳：192.0.2.2',
  });
  expect(page.root.findAll(node => node.type === 'tag' && node.props.children === '成功')).toHaveLength(0);
  await refresh();
  expect(alerts()[0].props.message).toContain('无法核实');
  await refresh();
  expect(alerts()).toHaveLength(0);
  const table = page.root.findAllByType('table').find(t => t.props.dataSource[0]?.target_ip)!;
  expect(table.props.columns.find(c => c.dataIndex === 'scheduling').render(table.props.dataSource[0].scheduling))
    .toBe('调度就绪');
  act(() => page.unmount());
});

test('only shows refresh feedback after a click and reuses an in-flight poll', async () => {
  jest.useFakeTimers();
  const running = {
    success: true,
    data: {
      operation_id: 'op', revision: 1, status: 'RUNNING', commit_state: 'PENDING', mode: 'add_region',
      regions: [{ cm_location: 2, target_ip: '192.0.2.2', phase: 'START_AND_INIT', result: 'RUNNING' }],
    },
  };
  jest.mocked(getOmsScaleOutContext).mockResolvedValueOnce({
    success: true, data: { component: 'oms-ce', regions: [region], operation_id: 'op' },
  });
  let finish: (result: API.OBResponse) => void;
  const getStatus = jest.mocked(getOmsScaleOutOperation).mockReset()
    .mockResolvedValueOnce(running)
    .mockImplementation(() => new Promise(resolve => { finish = resolve; }));
  let page: import('react-test-renderer').ReactTestRenderer;
  const refresh = () => page.root.findAllByType('button').find(b => b.props.children === '刷新状态')!;
  const tick = () => act(async () => { jest.advanceTimersByTime(3000); });
  try {
    await act(async () => { page = create(<ScaleOut />); });
    await tick();
    expect(getStatus).toHaveBeenCalledTimes(2);
    expect(refresh().props.loading).toBe(false);
    act(() => { refresh().props.onClick(); });
    expect(refresh().props.loading).toBe(true);
    expect(getStatus).toHaveBeenCalledTimes(2);
    await act(async () => { finish(running); });
    expect(refresh().props.loading).toBe(false);

    jest.mocked(errorHandler).mockClear();
    let fail: (reason: Error) => void;
    getStatus.mockReturnValueOnce(new Promise((_, reject) => { fail = reject; }));
    act(() => { refresh().props.onClick(); });
    expect(getStatus).toHaveBeenCalledTimes(3);
    expect(refresh().props.loading).toBe(true);
    await tick();
    expect(getStatus).toHaveBeenCalledTimes(3);
    await act(async () => { fail(new Error('Network Error')); });
    expect(errorHandler).toHaveBeenCalledTimes(1);
    expect(refresh().props.loading).toBe(false);
    await tick();
    expect(getStatus).toHaveBeenCalledTimes(4);
    expect(refresh().props.loading).toBe(false);
    await act(async () => { finish(running); });
  } finally {
    getStatus.mockReset();
    act(() => page?.unmount());
    jest.useRealTimers();
  }
});

test('ignores a pending status response after switching deployments', async () => {
  jest.mocked(getOmsScaleOutContext)
    .mockResolvedValueOnce({ success: true, data: { regions: [region], operation_id: 'old' } })
    .mockResolvedValueOnce({ success: true, data: { regions: [region], can_start: true } });
  let finish: (result: API.OBResponse) => void;
  jest.mocked(getOmsScaleOutOperation).mockReturnValueOnce(new Promise(resolve => { finish = resolve; }));
  let page: import('react-test-renderer').ReactTestRenderer;
  try {
    await act(async () => { page = create(<ScaleOut />); });
    expect(getOmsScaleOutOperation).toHaveBeenLastCalledWith('demo', 'old');
    await act(async () => { page.root.findByType('select').props.onChange('other'); });
    await act(async () => {
      finish({ success: true, data: { operation_id: 'old', status: 'RUNNING', regions: [] } });
    });
    expect(JSON.stringify(page.toJSON())).not.toContain('扩容任务 old');
    expect(page.root.findAllByType('button').some(b => b.props.children === '刷新状态')).toBe(false);
  } finally {
    act(() => page?.unmount());
  }
});

test('polls through READY_TO_COMMIT and waits for a slow heartbeat query', async () => {
  jest.useFakeTimers();
  const response = (status: string, commit_state: string, revision: number) => ({
    success: true,
    data: {
      operation_id: 'op', revision, status, commit_state, mode: 'add_nodes',
      allowed_actions: commit_state === 'READY_TO_COMMIT' ? ['resume'] : [],
      regions: [{ cm_location: 1, target_ip: '192.0.2.2', result: status, scheduling: 'NOT_READY' }],
    },
  });
  jest.mocked(getOmsScaleOutContext).mockResolvedValue({
    success: true, data: { component: 'oms-ce', regions: [region], operation_id: 'op' },
  });
  let finish: (result: API.OBResponse) => void;
  const getStatus = jest.mocked(getOmsScaleOutOperation).mockReset()
    .mockResolvedValueOnce(response('RUNNING', 'PENDING', 1))
    .mockResolvedValueOnce(response('SUCCESS', 'READY_TO_COMMIT', 2))
    .mockReturnValueOnce(new Promise(resolve => { finish = resolve; }));
  let page: import('react-test-renderer').ReactTestRenderer;
  const tick = () => act(async () => { jest.advanceTimersByTime(3000); });
  try {
    await act(async () => { page = create(<ScaleOut />); });
    await tick();
    expect(getStatus).toHaveBeenCalledTimes(2);
    expect(page.root.findAll(node => node.type === 'tag' && node.props.children === '成功')).toHaveLength(0);
    const recovery = page.root.findByProps({ children: '重试提交' });
    expect(recovery.props.type).not.toBe('primary');
    expect(page.root.findAllByProps({ children: '继续本次扩容' })).toHaveLength(0);
    await tick();
    await tick();
    expect(getStatus).toHaveBeenCalledTimes(3);
    await act(async () => { finish(response('SUCCESS', 'COMMITTED', 3)); });
    expect(page.root.findAll(node => node.type === 'alert' && node.props.message === '拓扑已提交，新增节点调度未就绪')).toHaveLength(1);
    await tick();
    expect(getStatus).toHaveBeenCalledTimes(3);
  } finally {
    act(() => page?.unmount());
    jest.useRealTimers();
  }
});

describe('OMS scale-out task regions', () => {
  const target = { cm_location: 0, cm_region: 'bj', cm_region_cn: '北京', cm_nodes: ['192.0.2.2'] };
  const row = { cm_location: target.cm_location, target_ip: target.cm_nodes[0], result: 'SUCCESS' };
  const operation = { operation_id: 'task', mode: 'add_region', revision: 1, baseline_topology: [region, target] };
  let page: import('react-test-renderer').ReactTestRenderer;

  beforeEach(() => {
    jest.mocked(getOmsScaleOutContext).mockResolvedValue({
      success: true, data: { operation_id: 'task', component: 'oms-ce', regions: [region] },
    });
  });
  afterEach(() => { act(() => page.unmount()); });

  it.each([
    {
      status: 'RUNNING', commit_state: 'PENDING', regions: [{ ...row, result: 'RUNNING' }],
      expected: '北京（0）',
    },
    {
      status: 'SUCCESS', commit_state: 'COMMITTED', regions: [row],
      final_topology: [region, { ...target, cm_region_cn: '北京新区' }], expected: '北京新区（0）',
    },
  ])('shows the new region while the deployment context is unchanged ($status)', async ({ expected, ...state }) => {
    jest.mocked(getOmsScaleOutOperation).mockResolvedValueOnce({ success: true, data: { ...operation, ...state } });
    await act(async () => { page = create(<ScaleOut />); });
    const { columns, dataSource } = page.root.findByType('table').props;
    expect(columns[0].render(dataSource[0].cm_location, dataSource[0])).toBe(expected);
  });

  it('falls back to the deployment region when the task has no topology snapshots', async () => {
    jest.mocked(getOmsScaleOutOperation).mockResolvedValueOnce({
      success: true, data: {
        operation_id: 'task', mode: 'add_nodes', status: 'FAILED',
        regions: [{ ...row, cm_location: region.cm_location, result: 'FAILED' }],
      },
    });
    await act(async () => { page = create(<ScaleOut />); });
    const { columns, dataSource } = page.root.findByType('table').props;
    expect(columns[0].render(dataSource[0].cm_location, dataSource[0])).toBe('hz（1）');
  });

  it('uses the same task region for existing nodes and manual close options', async () => {
    const retained = { ...region, cm_region_cn: '杭州' };
    jest.mocked(getOmsScaleOutOperation).mockResolvedValueOnce({
      success: true, data: {
        ...operation, mode: 'add_nodes', status: 'WAITING', allowed_actions: ['close'],
        baseline_topology: [retained, target],
        regions: [
          { cm_location: region.cm_location, target_ip: '192.0.2.3', result: 'SUCCESS' },
          { ...row, result: 'FAILED' },
        ],
      },
    });
    await act(async () => { page = create(<ScaleOut />); });
    const { columns, dataSource } = page.root.findByType('table').props;
    expect(columns[0].render(dataSource[0].cm_location, dataSource[0])).toBe('杭州（1）');
    expect(page.root.findByType('fieldset').props.options).toEqual([{ label: '杭州（1） · 192.0.2.3', value: 1 }]);
  });
});

describe('OMS scale-out live progress', () => {
  const node = {
    cm_location: 1, target_ip: '192.0.2.2', phase: 'START_AND_INIT', result: 'RUNNING',
    last_probe_at: 100, probe: 'CONTAINER_RUNNING',
    events: [{ at: 95, code: 'SERVICE_LOG', message: 'nginx: started' }],
  };
  const running = {
    operation_id: 'live', revision: 1, status: 'RUNNING', commit_state: 'PENDING',
    mode: 'add_nodes', regions: [node], created_at: 50,
  };
  let page: import('react-test-renderer').ReactTestRenderer;
  const getStatus = jest.mocked(getOmsScaleOutOperation);
  const tick = () => act(async () => { jest.advanceTimersByTime(3000); });
  const text = () => JSON.stringify(page.toJSON());
  const location = require('@umijs/max').history.location;

  beforeEach(() => {
    jest.useFakeTimers().setSystemTime(100000);
    getStatus.mockReset();
    jest.mocked(getOmsScaleOutContext).mockResolvedValue({
      success: true, data: { component: 'oms-ce', regions: [region], operation_id: 'live' },
    });
  });

  afterEach(() => {
    act(() => page?.unmount());
    location.search = '?deployment=demo';
    jest.useRealTimers();
  });

  it('restores a deep link, retries a failed first request and keeps polling the same revision', async () => {
    location.search = '?deployment=demo&operation=live';
    jest.mocked(getOmsScaleOutContext).mockResolvedValueOnce({ success: false });
    getStatus.mockRejectedValueOnce(new Error('offline'))
      .mockResolvedValueOnce({ success: false })
      .mockResolvedValueOnce({ success: true, data: running })
      .mockResolvedValueOnce({ success: false })
      .mockResolvedValueOnce({ success: true, data: {
        ...running, regions: [{ ...node, phase: 'VERIFY', probe: 'INIT_SUCCESS', last_probe_at: 112 }],
      } });
    await act(async () => { page = create(<ScaleOut />); });
    expect(getStatus).toHaveBeenCalledWith('demo', 'live');
    expect(text()).toContain('正在自动重试');
    expect(text()).not.toContain('开始扩容');
    await tick();
    expect(text()).toContain('正在自动重试');
    await tick();
    expect(text()).toContain('每 3 秒自动刷新');
    expect(text()).toContain('已用时 00:00:56');
    expect(text()).toContain('最近探测');
    expect(text()).toContain('nginx: started');
    expect(page.root.findByProps({ 'aria-current': 'step' }).children).toContain('启动初始化');
    await tick();
    expect(text()).toContain('上次查询结果');
    expect(text()).toContain('nginx: started');
    await tick();
    expect(text()).not.toContain('正在自动重试');
    expect(text()).toContain('OMS service start successfully');
    expect(page.root.findByProps({ 'aria-current': 'step' }).children).toContain('验证节点');
    expect(getStatus).toHaveBeenCalledTimes(5);
  });

  it('offers the current operation when the bookmarked one is unavailable', async () => {
    location.search = '?deployment=demo&operation=old';
    getStatus.mockResolvedValueOnce({ success: false }).mockResolvedValue({ success: true, data: running });
    await act(async () => { page = create(<ScaleOut />); });
    expect(getStatus).toHaveBeenCalledWith('demo', 'old');
    const link = page.root.findByType('alert').props.description;
    expect(link.props.children).toBe('查看当前扩容任务');
    await act(async () => { link.props.onClick(); });
    expect(getStatus).toHaveBeenLastCalledWith('demo', 'live');
    expect(text()).not.toContain('正在自动重试');
    expect(text()).toContain('nginx: started');
  });

  it('opens failed nodes, preserves the successful node and stops polling while waiting for recovery', async () => {
    getStatus.mockResolvedValueOnce({ success: true, data: {
      ...running, status: 'WAITING', commit_state: 'PARTIAL', allowed_actions: ['resume'], updated_at: 96,
      regions: [
        { ...node, result: 'FAILED', error: 'Initialization failed', probe: 'INIT_FAILED' },
        { cm_location: 2, target_ip: '192.0.2.3', phase: 'COMPLETED', result: 'SUCCESS' },
      ],
    } });
    await act(async () => { page = create(<ScaleOut />); });
    expect(text()).toContain('已通过验证的节点 1/2');
    expect(text()).toContain('继续本次扩容');
    expect(text()).not.toContain('自动刷新');
    expect(text()).not.toContain('运行预检');
    const failed = page.root.findByProps({ open: true });
    expect(failed.findByType('summary').children).toContain(node.target_ip);
    expect(text()).toContain('Initialization failed');
    await tick();
    expect(text()).toContain('已用时 00:00:46');
    expect(getStatus).toHaveBeenCalledTimes(1);
  });
});
