import React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';

const mockModels: Record<string, any> = {};
jest.mock('@umijs/max', () => ({
  getLocale: () => 'zh-CN',
  useModel: (name: string) => mockModels[name],
}));
jest.mock('@/utils/intl', () => ({
  intl: { formatMessage: ({ defaultMessage }: any) => defaultMessage },
}));
jest.mock('@/utils/useRequest', () => () => ({}));
jest.mock('@/utils', () => ({}));
jest.mock('@/utils/encrypt', () => ({}));
jest.mock('@/services/ob-deploy-web/Common', () => ({}));
jest.mock('@/services/ocp_installer_backend/OCP', () => ({}));
jest.mock('@/component/CustomAlert', () => () => null);
jest.mock('@/component/CustomFooter', () => () => null);
jest.mock('@/component/ExitBtn', () => () => null);
jest.mock('@/component/OCPPreCheck/helper', () => ({}));
jest.mock('@/component/OCPPreCheck/CheckInfo/ConfigInfo', () => () => null);
jest.mock('@/component/OCPPreCheck/CheckInfo/ConnectInfo', () => () => null);
jest.mock('@/component/OCPPreCheck/CheckInfo/ResourceInfo', () => () => null);
jest.mock('@ant-design/pro-components', () => ({ ProCard: 'section' }));
jest.mock('antd', () => ({
  Button: 'button',
  Col: 'div',
  Row: 'div',
  Space: 'div',
  Tag: 'span',
  Tooltip: 'div',
}));

const CheckInfo = require('@/component/OCPPreCheck/CheckInfo').default;

function renderProducts(versionType: 'ce' | 'business', isNewDB = true) {
  mockModels.global = {
    ocpConfigData: {
      components: {
        ocpserver: { version: '4.4.2' },
        oceanbase: { version: '4.3.5.3' },
        obproxy: { version: '4.3.6.1' },
      },
    },
  };
  mockModels.ocpInstallData = {
    ocpVersionInfo: { versionType: 'ce' },
    obVersionInfo: { versionType: 'ce' },
    obproxyVersionInfo: { versionType },
  };
  return renderToStaticMarkup(<CheckInfo isNewDB={isNewDB} />)
    .replace(/<[^>]+>/g, ' ')
    .replace(/\s+/g, ' ');
}

test.each<['ce' | 'business', string]>([
  ['ce', '社区版'],
  ['business', '商业版'],
])('OBProxy shows its own %s edition', (type, label) => {
  const products = renderProducts(type);
  expect(products).toContain(`OBProxy ${label} V 4.3.6.1`);
  expect(products).toContain('OCP 社区版 V 4.4.2');
  expect(products).toContain('OceanBase 社区版 V 4.3.5.3');
});

test('external MetaDB installation omits OBProxy', () => {
  expect(renderProducts('ce', false)).not.toContain('OBProxy');
});
