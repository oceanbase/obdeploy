import { getPublicKey } from '@/services/ob-deploy-web/Common';
import { takeoverOmsForScaleOut } from '@/services/ob-deploy-web/omsScaleOut';
import { clusterNameReg, serverReg } from '@/utils';
import { encrypt } from '@/utils/encrypt';
import { Alert, Button, Form, Input, InputNumber } from 'antd';
import { useEffect, useRef, useState } from 'react';
import styles from './ScaleOut.less';
import { formatScaleOutMessage as t, type ScaleOutMessageKey } from './scaleOutI18n';

type TakeoverForm = API.BodyTakeoverOms & { name: string };

const errors: Record<string, ScaleOutMessageKey> = {
  NAME_EXISTS: 'NameExists',
  ALREADY_MANAGED: 'AlreadyManaged',
  INVALID_INPUT: 'InvalidConnection',
  TOPOLOGY: 'InvalidTopology',
  IMAGE: 'InvalidImage',
  MOUNTS: 'InvalidMounts',
  TLS: 'CustomCertificate',
  METADB: 'InvalidMetadata',
  DISCOVERY_FAILED: 'DiscoveryFailed',
};

export default function ScaleOutTakeover({ loading, onLoading, onSuccess }: {
  loading: boolean;
  onLoading: (value: boolean) => void;
  onSuccess: (name: string, version: string) => void;
}) {
  const [error, setError] = useState<ScaleOutMessageKey>();
  const submitting = useRef(false);
  useEffect(() => () => { submitting.current = false; }, []);
  const submit = async ({ name, password, ...connection }: TakeoverForm) => {
    if (submitting.current) return;
    submitting.current = true;
    onLoading(true);
    setError(undefined);
    try {
      const key = await getPublicKey();
      if (!submitting.current) return;
      const encrypted = key.data && encrypt(password || '', key.data);
      if (!encrypted) {
        setError('EncryptionFailed');
        return;
      }
      const { success, data } = await takeoverOmsForScaleOut(name, { ...connection, password: encrypted });
      if (!submitting.current) return;
      if (success && data?.success && data.name === name) {
        // Success unmounts this form. Clear the parent loading state first.
        submitting.current = false;
        onLoading(false);
        onSuccess(name, data.version);
      } else {
        setError(errors[data?.error] || 'TakeoverFailed');
      }
    } catch {
      if (submitting.current) setError('TakeoverFailed');
    } finally {
      if (submitting.current) onLoading(false);
      submitting.current = false;
    }
  };

  const rule = (pattern: RegExp, message: ScaleOutMessageKey) => [
    { required: true, pattern, message: t(message) },
  ];
  return (
    <Form layout="vertical" initialValues={{ port: 22 }} disabled={loading}
      onFinish={submit} onValuesChange={() => setError(undefined)}>
      <Alert type="info" showIcon message={t('TakeoverHint')} />
      <div className={styles.takeoverFields}>
        <Form.Item name="name" label={t('DeploymentName')} rules={rule(clusterNameReg, 'InvalidName')}>
          <Input maxLength={32} />
        </Form.Item>
        <Form.Item name="host" label={t('SourceHost')} rules={rule(serverReg, 'InvalidHost')}>
          <Input placeholder="192.0.2.1" />
        </Form.Item>
        <Form.Item name="container_name" label={t('SourceContainer')}
          rules={rule(/^[a-zA-Z0-9][a-zA-Z0-9_.-]*$/, 'InvalidContainer')}>
          <Input />
        </Form.Item>
        <Form.Item name="user" label={t('SshUser')} rules={rule(/^[a-zA-Z_][a-zA-Z0-9_-]{0,31}$/, 'InvalidUser')}>
          <Input autoComplete="username" />
        </Form.Item>
        <Form.Item name="password" label={t('SshPassword')}>
          <Input.Password autoComplete="current-password" placeholder={t('PasswordHint')} />
        </Form.Item>
        <Form.Item name="port" label={t('SshPort')}
          rules={[{ required: true, type: 'integer', min: 1, max: 65535, message: t('InvalidPort') }]}>
          <InputNumber min={1} max={65535} style={{ width: '100%' }} />
        </Form.Item>
      </div>
      {error && <Alert type="error" showIcon message={t(error)} />}
      <Button type="primary" htmlType="submit" loading={loading} className={styles.footerAction}>
        {t('Takeover')}
      </Button>
    </Form>
  );
}
