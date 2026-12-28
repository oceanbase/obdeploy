import { useEffect, useState } from 'react';
import { formatScaleOutMessage as t, type ScaleOutMessageKey } from './scaleOutI18n';
import styles from './ScaleOut.less';

export const POLL_SECONDS = 3;

const phases = ['PRECHECK', 'DISTRIBUTE_CONFIG', 'START_AND_INIT', 'VERIFY', 'COMPLETED'];
const labels: Record<string, ScaleOutMessageKey> = {
  PRECHECK: 'TargetPrecheck',
  DISTRIBUTE_CONFIG: 'DistributeConfig',
  START_AND_INIT: 'StartAndInit',
  VERIFY: 'VerifyNode',
  COMPLETED: 'CommitTopology',
};
const events: Record<string, ScaleOutMessageKey> = {
  STARTED: 'Accepted',
  PRECHECK: 'CheckingTarget',
  DISTRIBUTE_CONFIG: 'SendingConfig',
  START_AND_INIT: 'Initializing',
  VERIFY: 'CheckingService',
  COMPLETED: 'NodePassed',
  COMMITTED: 'TopologySaved',
  RESUMED: 'RetryNode',
  FAILED: 'NodeFailed',
  INTERRUPTED: 'WorkerStopped',
  CONTAINER_RUNNING: 'ContainerRunning',
  PROBE_FAILED: 'ProbeFailed',
  CONTAINER_STOPPED: 'ContainerStopped',
  LOGS_UNAVAILABLE: 'LogsUnavailable',
  INIT_SUCCESS: 'InitSuccess',
  INIT_FAILED: 'InitFailed',
  RETRY_RUNNING: 'RetryRunning',
  RETRY_SUCCESS: 'RetrySuccess',
  RETRY_FAILED: 'RetryFailed',
};

const eventText = (code: string) => Object.prototype.hasOwnProperty.call(events, code)
  ? t(events[code]) : t('Unknown');
const clock = (seconds: number) => new Date(seconds * 1000).toLocaleTimeString();

function Elapsed({ operation, stale }: { operation: API.OmsScaleOutOperation; stale: boolean }) {
  const [now, setNow] = useState(Date.now);
  const active = operation.status === 'RUNNING' || operation.commit_state === 'READY_TO_COMMIT';
  useEffect(() => {
    if (!active || stale || !operation.created_at) return;
    setNow(Date.now());
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, [active, stale, operation.created_at]);
  const end = active ? now / 1000 : operation.updated_at;
  if (!end || !operation.created_at) return null;
  const duration = Math.max(0, Math.floor(end - operation.created_at));
  const time = [Math.floor(duration / 3600), Math.floor(duration / 60) % 60, duration % 60]
    .map(n => String(n).padStart(2, '0')).join(':');
  return <span>{t('Elapsed', { time })}</span>;
}

function NodeProgress({ row, operation }: {
  row: API.OmsScaleOutRegionResult;
  operation: API.OmsScaleOutOperation;
}) {
  const failed = row.result === 'FAILED';
  const committed = operation.commit_state === 'COMMITTED' && !failed;
  const committing = operation.commit_state === 'READY_TO_COMMIT';
  const current = phases.indexOf(row.phase);
  const logs = [...(row.events || [])];
  if (committed && operation.updated_at) logs.push({ at: operation.updated_at, code: 'COMMITTED' });
  return (
    <>
      <ol className={styles.phases} aria-label={t('ExecuteScaleOut')}>
        {phases.map((phase, index) => {
          const done = index < current || committed;
          const active = !done && index === current && (phase !== 'COMPLETED' || committing);
          return (
            <li key={phase} aria-current={active ? 'step' : undefined}
              className={done ? styles.done : active ? failed ? styles.failed : styles.active : undefined}>
              <span>{done ? '✓' : active && failed ? '×' : index + 1}</span>
              {t(labels[phase])}
            </li>
          );
        })}
      </ol>
      <div className={styles.logTitle}>
        <strong>{t('ExecutionLog')}</strong>
        {row.last_probe_at && row.probe && (
          <span>{t('LastProbe', { time: clock(row.last_probe_at) })} · {eventText(row.probe)}</span>
        )}
      </div>
      <div className={styles.logs}>
        {!logs.length && <div>{eventText(row.phase)}</div>}
        {logs.slice(-8).map(({ at, code, message }, index) => (
          <div key={`${at}-${index}`}>
            <time dateTime={new Date(at * 1000).toISOString()}>{clock(at)}</time>
            <span>{code === 'SERVICE_LOG' ? message : eventText(code)}</span>
          </div>
        ))}
        {failed && row.error && <div className={styles.nodeError}>{row.error}</div>}
      </div>
    </>
  );
}

export default function ScaleOutProgress({ operation, stale, schedulingWarning, regionName }: {
  operation: API.OmsScaleOutOperation;
  stale: boolean;
  schedulingWarning: boolean;
  regionName: (location: number) => string;
}) {
  const rows = operation.regions || [];
  const passed = rows.filter(row => row.result === 'SUCCESS').length;
  const committed = operation.commit_state === 'COMMITTED';
  const committing = operation.commit_state === 'READY_TO_COMMIT';
  const running = operation.status === 'RUNNING' || committing;
  const single = rows.length === 1 ? rows[0] : undefined;
  let heading = t('Running');
  let hint = t('AutomaticNext');
  let tone = styles.running;
  if (stale) {
    heading = t('LastSnapshot');
    hint = '';
    tone = styles.warning;
  } else if (committed) {
    const partial = operation.status === 'PARTIALLY_COMPLETED';
    heading = t(partial ? 'PartiallyCompleted' : schedulingWarning ? 'TopologySaved' : 'ScaleOutSuccess');
    hint = '';
    tone = partial || schedulingWarning ? styles.warning : styles.success;
  } else if (committing) {
    heading = t('Committing');
  } else if (!running) {
    heading = t(operation.status === 'WAITING' ? 'NeedsAttention' : 'NodeFailed');
    hint = t(operation.allowed_actions?.includes('resume') ? 'ReviewBeforeResume' : 'CheckErrors');
    tone = styles.failure;
  } else if (single?.result === 'RUNNING') {
    heading = eventText(single.phase);
    if (single.phase === 'START_AND_INIT') {
      if (single.probe === 'CONTAINER_RUNNING') hint = t('WaitingService');
      if (single.probe === 'RETRY_RUNNING') heading = t('RetryRunning');
    }
  }

  return (
    <section className={styles.progress}>
      <div aria-live="polite">
        <h3 className={tone}>{running && !stale && <i aria-hidden="true" />}{heading}</h3>
        {hint && <p>{hint}</p>}
      </div>
      <div className={styles.taskBar}>
        <span>{t(operation.mode === 'add_nodes' ? 'AddNodes' : 'AddRegion')} · {single
          ? <b>{regionName(single.cm_location)} · {single.target_ip}</b>
          : t('NodeCount', { passed, total: rows.length })}</span>
        <Elapsed operation={operation} stale={stale} />
      </div>
      {rows.map(row => {
        const detail = <NodeProgress row={row} operation={operation} />;
        if (single) return <div key={row.target_ip}>{detail}</div>;
        return (
          <details key={row.target_ip} className={styles.node} open={row.result === 'FAILED'}>
            <summary>
              {regionName(row.cm_location)} · {row.target_ip} · {row.result === 'FAILED'
                ? t('NodeFailed') : eventText(row.phase)}
            </summary>
            {detail}
          </details>
        );
      })}
    </section>
  );
}
