# Deploying commercial OBProxy

[中文使用与验收说明](README_CN.md)

Use `obproxy-commercial-only-example.yaml` to deploy commercial OBProxy (ODP)
in front of an existing OceanBase cluster. The existing `obproxy-only-example.yaml`
continues to target the community edition, `obproxy-ce`.

## Package identity

Obtain the commercial RPM from an authorized distribution channel. Its RPM name
must be `obproxy`; do not rename an `obproxy-ce` RPM or create a plugin-directory
symlink to change its edition. OBD already provides commercial lifecycle plugins.
The two editions have different RPM layouts:

| Component | Binary inside the RPM | Library directory inside the RPM |
| --- | --- | --- |
| `obproxy` | `/opt/taobao/install/obproxy-<version>/bin/obproxy` | `/opt/taobao/install/obproxy-<version>/lib` |
| `obproxy-ce` | `/home/admin/obproxy-<version>/bin/obproxy` | `/home/admin/obproxy-<version>/lib` |

OBD installs these into `bin/obproxy` and `lib` under the configured `home_path`.
Keep the edition-specific file maps. The OBD RPM build already shares the common
scripts and workflows while retaining the CE file-map overrides.

## Import and configure

Verify the downloaded RPM against the publisher's checksum when available, then
import it as the same controller user who will manage the deployment:

```bash
obd mirror clone /path/to/obproxy-<version>-<release>.<arch>.rpm
obd mirror list local
cp /usr/obd/example/obproxy/obproxy-commercial-only-example.yaml ./commercial-obproxy.yaml
chmod 600 ./commercial-obproxy.yaml
```

For a source checkout, copy the example from `example/obproxy/` instead.
Edit the copy before deploying:

- Keep the component key `obproxy`. Set `version` to the imported version and
  uncomment `package_hash`, using the **md5 column from `obd mirror list local`**
  to select the exact build. This OBD identifier is not the RPM's SHA-256.
- Set the actual server address, SSH user/key, writable `home_path`, and unused
  ports. Match the RPM architecture to the target host. For containers, provide
  a non-loopback network interface; a loopback-only container is insufficient.
- Set `rs_list` to the existing OceanBase root servers' SQL addresses and
  `cluster_name` to that cluster's name. This example does not deploy a database
  and does not use a public ConfigServer.
- Set a strong `obproxy_sys_password` for OBProxy's `root@proxysys` management
  account. Set `observer_sys_password` to the existing database's `proxyro@sys`
  password. They are different credentials. Ensure that account has the
  permissions required by your OceanBase/ODP version before testing routing.
- The three compatibility flags match the existing standalone CE example:
  `enable_cluster_checkout: false`, `skip_proxy_sys_private_check: true`, and
  `enable_strict_kernel_release: false`. They disable the corresponding checks;
  review them against your deployment policy rather than treating them as
  commercial-edition requirements. Restrict access to SQL, management, RPC and
  metrics ports to the intended networks.

## Deploy and verify

Choose a new deployment name and check the destination paths/ports are unused:

```bash
obd cluster deploy commercial-proxy -c ./commercial-obproxy.yaml
obd cluster start commercial-proxy
obd cluster display commercial-proxy
```

Check the registered package, process and listeners. Use an authenticated
`root@proxysys` connection and `SHOW PROXYCONFIG` to check the effective ports
and `rootservice_cluster_name`. Separately connect through the proxy as a real
database tenant user and run `SELECT 1`; management login alone does not verify
backend routing. Supply passwords interactively or through a protected client
configuration, not in command-line arguments.

During an approved maintenance window, normal lifecycle commands apply:

```bash
obd cluster restart commercial-proxy
obd cluster stop commercial-proxy
obd cluster start commercial-proxy
```

Recheck management and tenant SQL after each start/restart, and verify listeners
close after stop. Do not use redeploy/destroy as a retry for a startup failure.

## Validation scope

On 2026-10-20, the existing `dev_4.8.0` implementation at `bc459a36b` was tested
with `obproxy-4.4.2.0-142026093010.el7.x86_64.rpm` in a fresh, isolated Linux
container using OBD from source. The RPM's locally computed SHA-256 was
`335073523cf542d3b9ee5ce54cc8ea36687bbf65539ab2ee4f3e57b701aeb00d`.
Import, deploy, start, display, restart, stop and start-after-stop passed;
authenticated `root@proxysys` configuration queries passed, and all three
listeners closed after stop. No production plugin changes were necessary.

The test had no OceanBase backend and only one OBProxy version: tenant routing,
database compatibility, cross-version upgrade, other architectures and a built
OBD RPM were **not** verified by that smoke test. These need separate acceptance
tests before a production rollout.
