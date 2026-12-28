import { request } from '@umijs/max';

// Up to 128 regions are checked in batches of eight, including the recheck at start.
const precheckTimeout = 20 * 60 * 1000;

const root = (name: string) => `/api/v1/oms/deployments/${encodeURIComponent(name)}/scale_out`;

export async function takeoverOmsForScaleOut(name: string, connection: API.BodyTakeoverOms) {
  return request<API.OBResponse>(`${root(name)}/takeover`, {
    method: 'POST',
    data: connection,
    timeout: precheckTimeout,
  });
}

export async function getOmsScaleOutContext(name: string, options?: { [key: string]: any }) {
  return request<API.OBResponse>(`${root(name)}/context`, {
    method: 'GET',
    ...(options || {}),
  });
}

export async function precheckOmsScaleOut(name: string, spec: Record<string, any>, options?: { [key: string]: any }) {
  return request<API.OBResponse>(`${root(name)}/precheck`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    timeout: precheckTimeout,
    data: { spec },
    ...(options || {}),
  });
}

export async function startOmsScaleOut(
  name: string,
  body: API.OmsScaleOutStartRequest,
  options?: { [key: string]: any },
) {
  return request<API.OBResponse>(root(name), {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    timeout: precheckTimeout,
    data: body,
    ...(options || {}),
  });
}

export async function getOmsScaleOutOperation(
  name: string,
  operationId: string,
  options?: { [key: string]: any },
) {
  return request<API.OBResponse>(`${root(name)}/operations/${encodeURIComponent(operationId)}`, {
    method: 'GET',
    timeout: 30000,
    headers: { 'Cache-Control': 'no-cache' },
    ...(options || {}),
  });
}

export async function resumeOmsScaleOut(
  name: string,
  operationId: string,
  expectedRevision: number,
  options?: { [key: string]: any },
) {
  return request<API.OBResponse>(`${root(name)}/operations/${encodeURIComponent(operationId)}/resume`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    data: { expected_revision: expectedRevision },
    ...(options || {}),
  });
}

export async function previewOmsScaleOutClose(
  name: string,
  operationId: string,
  body: API.OmsScaleOutCloseBase,
  options?: { [key: string]: any },
) {
  return request<API.OBResponse>(`${root(name)}/operations/${encodeURIComponent(operationId)}/close-preview`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    data: body,
    ...(options || {}),
  });
}

export async function closeOmsScaleOut(
  name: string,
  operationId: string,
  body: API.OmsScaleOutCloseRequest,
  options?: { [key: string]: any },
) {
  return request<API.OBResponse>(`${root(name)}/operations/${encodeURIComponent(operationId)}/close`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    data: body,
    ...(options || {}),
  });
}
