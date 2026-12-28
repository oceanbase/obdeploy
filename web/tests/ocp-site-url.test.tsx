import React, { useState } from 'react';
import Form, { Field, useForm } from 'rc-field-form';
import { act, create } from 'react-test-renderer';

const mockModels: Record<string, any> = {};
jest.mock('@umijs/max', () => ({
  getLocale: () => 'zh-CN',
  useModel: (name: string) => mockModels[name],
}));
jest.mock('@/constant/configuration', () => ({}));
jest.mock('@/pages/constants', () => ({}));
jest.mock('@/utils', () => ({}));
jest.mock('@/utils/helper', () => ({}));
jest.mock('@/utils/intl', () => ({ intl: { formatMessage: () => '' } }));
jest.mock('@/component/CustomPasswordInput', () => () => null);
jest.mock('@ant-design/icons', () => ({ QuestionCircleOutlined: 'i' }));
jest.mock('antd', () => ({
  Form: require('rc-field-form').default,
  Input: 'input',
  Button: 'button',
  Tooltip: 'span',
}));
jest.mock('@ant-design/pro-components', () => {
  const { Field } = require('rc-field-form');
  return {
    ProCard: 'section',
    ProForm: {
      Item: ({ name, children }: any) =>
        name ? <Field name={name}>{children}</Field> : children,
    },
    ProFormDigit: ({ name }: any) => (
      <Field name={name}>
        <input type="number" />
      </Field>
    ),
  };
});

const ServiceConfig = require('@/component/OCPConfigNew/ServiceConfig').default;

function Wizard({ savedUrl }: { savedUrl?: string }) {
  const [form] = useForm();
  const [siteUrlEdited, setSiteUrlEdited] = useState(!!savedUrl);
  const ocpserver = {
    servers: ['172.30.167.188'],
    port: 8080,
    ocp_site_url: savedUrl,
  };
  mockModels.global = {
    ocpConfigData: { components: { ocpserver } },
    setOcpConfigData: jest.fn(),
  };
  mockModels.ocpInstallData = {
    ocpVersionInfo: { version: '4.4.0' },
  };
  return (
    <Form form={form} initialValues={{ ocpserver }}>
      <ServiceConfig
        form={form}
        siteUrlEdited={siteUrlEdited}
        onSiteUrlEdit={() => setSiteUrlEdited(true)}
        setAdminMsgInfo={jest.fn()}
      />
    </Form>
  );
}

let view: import('react-test-renderer').ReactTestRenderer;

afterEach(() => {
  act(() => view?.unmount());
});

function renderWizard(savedUrl?: string) {
  act(() => {
    view = create(<Wizard savedUrl={savedUrl} />);
  });
  const form = view.root.findByType(ServiceConfig).props.form;
  const url = ['ocpserver', 'ocp_site_url'];
  const urlInput = () =>
    view.root
      .find((node) => node.type === Field && node.props.name?.[1] === url[1])
      .findByType('input');
  return {
    value: () => form.getFieldValue(url),
    displayedValue: () => urlInput().props.value,
    changePort: (port: number) =>
      act(() => form.setFieldValue(['ocpserver', 'port'], port)),
    editUrl: (value: string) =>
      act(() => {
        urlInput().props.onChange({ target: { value } });
      }),
  };
}

test('a saved OCP URL can be cleared and replaced without reverting', () => {
  const wizard = renderWizard('http://172.30.167.188:8080');
  for (const value of ['', 'h', 'https://vip.example.com:8443']) {
    wizard.editUrl(value);
    expect(wizard.displayedValue()).toBe(value);
    expect(wizard.value()).toBe(value);
  }
});

test('the default OCP URL follows the service port', () => {
  const wizard = renderWizard();
  expect(wizard.value()).toBe('http://172.30.167.188:8080');
  wizard.changePort(32669);
  expect(wizard.value()).toBe('http://172.30.167.188:32669');
});

test.each(['https://vip.example.com:8443', '', 'http://172.30.167.188:8080'])(
  'a port change preserves a manually entered URL %j',
  (value) => {
    const wizard = renderWizard();
    wizard.editUrl('https://temporary.example.com');
    wizard.editUrl(value);
    wizard.changePort(32669);
    expect(wizard.value()).toBe(value);
  },
);

test('a preconfigured OCP URL is preserved', () => {
  const wizard = renderWizard('https://ocp.example.com');
  wizard.changePort(32669);
  expect(wizard.value()).toBe('https://ocp.example.com');
});
