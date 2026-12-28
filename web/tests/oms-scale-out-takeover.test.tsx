import { act, create } from 'react-test-renderer';
import { getPublicKey } from '@/services/ob-deploy-web/Common';
import { encrypt } from '@/utils/encrypt';
import { takeoverOmsForScaleOut } from '@/services/ob-deploy-web/omsScaleOut';
import ScaleOutTakeover from '@/pages/Oms/ScaleOutTakeover';

jest.mock('@umijs/max', () => ({ getLocale: () => 'zh-CN' }));
jest.mock('@/services/ob-deploy-web/Common', () => ({ getPublicKey: jest.fn() }));
jest.mock('@/services/ob-deploy-web/omsScaleOut', () => ({ takeoverOmsForScaleOut: jest.fn() }));
jest.mock('@/utils/encrypt', () => ({ encrypt: jest.fn() }));
jest.mock('@/utils', () => ({ clusterNameReg: /./, serverReg: /./ }));
jest.mock('antd', () => ({
  Form: Object.assign(({ children, ...props }) => require('react').createElement('form', props, children), { Item: 'label' }),
  Input: Object.assign(() => null, { Password: 'input' }),
  Button: 'button', InputNumber: 'input', Alert: 'alert',
}));

const request = jest.mocked(takeoverOmsForScaleOut);
const onSuccess = jest.fn();
const onLoading = jest.fn();
const fields = { name: 'managed', user: 'admin', port: 22, host: '192.0.2.1', container_name: 'oms', password: 'secret' };
let page: import('react-test-renderer').ReactTestRenderer;
const submit = () => page.root.findByType('form').props.onFinish(fields);

beforeEach(() => {
  jest.clearAllMocks();
  jest.mocked(getPublicKey).mockResolvedValue({ success: true, data: 'key' });
  jest.mocked(encrypt).mockReturnValue('ciphertext');
  act(() => { page = create(<ScaleOutTakeover loading={false} onLoading={onLoading} onSuccess={onSuccess} />); });
});
afterEach(() => act(() => page.unmount()));

it('encrypts before submission and suppresses double clicks', async () => {
  request.mockResolvedValueOnce({ success: true, data: { success: true, name: 'managed', version: '4.2.15-ce' } });
  await act(async () => { await Promise.all([submit(), submit()]); });
  expect(encrypt).toHaveBeenCalledWith('secret', 'key');
  expect(request).toHaveBeenCalledTimes(1);
  expect(request).toHaveBeenCalledWith('managed', {
    user: 'admin', port: 22, host: '192.0.2.1', container_name: 'oms', password: 'ciphertext',
  });
  expect(onSuccess).toHaveBeenCalledWith('managed', '4.2.15-ce');
  expect(onLoading).toHaveBeenLastCalledWith(false);
});

it('does not send a password when encryption fails and allows retry after a conflict', async () => {
  jest.mocked(encrypt).mockReturnValueOnce(false);
  await act(async () => { await submit(); });
  expect(request).not.toHaveBeenCalled();
  request.mockResolvedValueOnce({ success: true, data: { success: false, error: 'NAME_EXISTS' } });
  await act(async () => { await submit(); });
  expect(page.root.findAllByType('alert').some(a => a.props.message.includes('名称已存在'))).toBe(true);
  expect(onSuccess).not.toHaveBeenCalled();
  expect(onLoading).toHaveBeenLastCalledWith(false);
});

it('allows retry with key-based SSH after a lost response', async () => {
  request.mockRejectedValueOnce(new Error('timeout'));
  await act(async () => { await submit(); });
  expect(onSuccess).not.toHaveBeenCalled();
  expect(onLoading).toHaveBeenLastCalledWith(false);
  request.mockResolvedValueOnce({ success: true, data: { success: true, name: 'managed', version: '4.2.15-ce' } });
  await act(async () => { await page.root.findByType('form').props.onFinish({ ...fields, password: undefined }); });
  expect(encrypt).toHaveBeenLastCalledWith('', 'key');
  expect(onSuccess).toHaveBeenCalledTimes(1);
});

it('does not submit after navigating away while fetching the public key', async () => {
  let resolveKey: (response: { success: boolean; data: string }) => void;
  jest.mocked(getPublicKey).mockReturnValueOnce(new Promise(resolve => { resolveKey = resolve; }));
  const pending = submit();
  act(() => page.unmount());
  resolveKey!({ success: true, data: 'key' });
  await pending;
  expect(request).not.toHaveBeenCalled();
});
