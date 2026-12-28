import en from '@/i18n/strings/en-US.json';
import zh from '@/i18n/strings/zh-CN.json';
import { getLocale } from '@umijs/max';
import { createIntl } from 'react-intl';

type ScaleOutKey<Key> = Key extends `OBD.pages.Oms.ScaleOut.${infer Name}` ? Name : never;
export type ScaleOutMessageKey = ScaleOutKey<keyof typeof import('@/i18n/strings/zh-CN.json')>;

const enIntl = createIntl({ locale: 'en-US', messages: en });
const zhIntl = createIntl({ locale: 'zh-CN', messages: zh });
export const getScaleOutIntl = () => /^en(?:-|$)/i.test(getLocale()) ? enIntl : zhIntl;

export function formatScaleOutMessage(
  key: ScaleOutMessageKey,
  values?: Record<string, string | number>,
) {
  return getScaleOutIntl().formatMessage({ id: `OBD.pages.Oms.ScaleOut.${key}` }, values);
}

export function formatScaleOutTitle() {
  return getScaleOutIntl().formatMessage({ id: 'OBD.pages.Guide.OmsScaleOut' });
}

export function formatRegion(region?: API.OmsScaleOutRegion) {
  if (!region) return '-';
  return formatScaleOutMessage(
    region.cm_is_default ? 'DefaultRegionWithCode' : 'RegionWithCode',
    { name: region.cm_region_cn || region.cm_region, code: region.cm_location },
  );
}

export function formatScaleOutReason(context?: API.OmsScaleOutContext) {
  switch (context?.reason_code) {
    case 'OPERATION_PENDING':
      return context.operation_id
        ? formatScaleOutMessage('OperationPending', { id: context.operation_id })
        : context.reason;
    case 'DEPLOYMENT_NOT_RUNNING':
      return formatScaleOutMessage('DeploymentNotRunning');
    case 'DEPLOYMENT_CONFIG_PENDING':
      return formatScaleOutMessage('DeploymentConfigPending');
    default:
      return context?.reason;
  }
}

export function formatPrecheckDetails(check: API.OmsScaleOutCheck) {
  switch (check.name) {
    case 'default_region':
      return formatScaleOutMessage('DefaultRegionCheckMessage');
    case 'heartbeat_db': {
      const detail = check.detail || '-';
      switch (check.message_code) {
        case 'HEARTBEAT_CREATE_DENIED':
          return formatScaleOutMessage('HeartbeatCreateDenied', { detail });
        case 'HEARTBEAT_CREATABLE':
          return formatScaleOutMessage('HeartbeatCreatable', { detail });
        case 'HEARTBEAT_PRIVILEGES_MISSING':
          return formatScaleOutMessage('HeartbeatPrivilegesMissing', { detail });
        case 'HEARTBEAT_AVAILABLE':
          return formatScaleOutMessage('HeartbeatAvailable', { detail });
        case 'HEARTBEAT_PROBE_FAILED':
          return formatScaleOutMessage('HeartbeatProbeFailed', { detail });
        default:
          return formatScaleOutMessage('HeartbeatDatabaseCheckMessage');
      }
    }
    case 'unique_location':
      return formatScaleOutMessage('RegionCodeCheckMessage');
    case 'metadb':
      if (check.result === 'PASSED') return formatScaleOutMessage('MetaDbReachable');
      if (check.message_code === 'METADB_REMOTE_ADDRESS_REQUIRED') {
        return formatScaleOutMessage('MetaDbRemoteAddressRequired');
      }
      if (check.message_code === 'METADB_TARGET_MYSQL_ERROR' && check.detail) {
        return formatScaleOutMessage('TargetMetaDbLoginFailed', { detail: check.detail });
      }
      if (check.message_code === 'METADB_TARGET_IMAGE_MISSING' && check.detail) {
        return formatScaleOutMessage('TargetMetaDbImageMissing', { image: check.detail });
      }
      if (check.message_code === 'METADB_TARGET_PROBE_FAILED') return formatScaleOutMessage('TargetMetaDbProbeFailed');
      if (check.detail) return formatScaleOutMessage('MetaDbUnreachable', { detail: check.detail });
      break;
    case 'influxdb':
      if (check.message_code === 'INFLUXDB_SOURCE_CONFIG_FAILED' && check.detail) {
        return formatScaleOutMessage('InfluxDbSourceFailed', { source: check.detail });
      }
      if (check.message_code === 'INFLUXDB_AUTH_FAILED' && check.detail) {
        return formatScaleOutMessage('InfluxDbAuthFailed', { address: check.detail });
      }
      if (check.message_code === 'INFLUXDB_INVALID_ADDRESS') return formatScaleOutMessage('InfluxDbInvalidAddress');
      if (check.detail) {
        return formatScaleOutMessage(check.result === 'PASSED' ? 'InfluxDbReachable' : 'InfluxDbUnreachable', {
          address: check.detail,
        });
      }
      break;
    case 'container':
      if (check.result === 'PASSED') return formatScaleOutMessage('ContainerNameAvailable');
      if (check.message_code === 'CONTAINER_NAME_OCCUPIED' && check.detail) {
        return formatScaleOutMessage('ContainerNameOccupied', { name: check.detail });
      }
      if (check.message_code === 'CONTAINER_PROBE_FAILED') return formatScaleOutMessage('ContainerProbeFailed');
      break;
    case 'directory': {
      if (check.result === 'PASSED') return formatScaleOutMessage('DirectoryAvailable');
      const path = check.detail || '-';
      switch (check.message_code) {
        case 'DIRECTORY_NOT_EMPTY':
          return formatScaleOutMessage('DirectoryNotEmpty', { path });
        case 'DIRECTORY_INACCESSIBLE':
          return formatScaleOutMessage('DirectoryInaccessible', { path });
        case 'DIRECTORY_CAPACITY':
          return formatScaleOutMessage('DirectoryCapacity', { path });
        case 'CONFIG_PATH_EXISTS':
          return formatScaleOutMessage('ConfigPathExists', { path });
        case 'INCOMPLETE_MOUNTS':
          return formatScaleOutMessage('IncompleteMounts');
        case 'MISSING_MOUNT':
          return formatScaleOutMessage('MissingMount');
        case 'DIRECTORY_PROBE_FAILED':
          return formatScaleOutMessage('DirectoryProbeFailed');
      }
      break;
    }
    case 'region_endpoint':
      if (check.message_code === 'CM_URL_INVALID') return formatScaleOutMessage('RegionEndpointInvalid');
      if (check.message_code === 'CM_URL_UNREACHABLE' && check.detail) {
        return formatScaleOutMessage('RegionEndpointUnreachable', { address: check.detail });
      }
      if (check.message_code === 'CM_PORT_REACHABLE' && check.detail) {
        return formatScaleOutMessage('RegionEndpointListening', { address: check.detail });
      }
      break;
  }
  return check.message || '-';
}
