from pathlib import Path

import pytest

from _deploy import DefaultConfigParser
from _plugin import ParamPlugin


PLUGINS = Path(__file__).resolve().parents[1] / 'plugins'
SERVER = '192.0.2.1'


def read_server_config(component, schema, global_config, server_config=None):
    cluster = DefaultConfigParser.to_cluster_config(component, {
        'servers': [SERVER],
        'global': global_config,
        SERVER: server_config or {},
    })
    params = ParamPlugin(component, str(PLUGINS / schema), schema.name, False).params
    cluster.update_temp_conf(params)
    return cluster.get_server_conf_with_default(cluster.servers[0])


def proxy_config(global_config, server_config=None):
    return read_server_config('obproxy-ce', Path('obproxy/4.3.0'), global_config, server_config)


def test_rs_list_with_no_config_server_or_vip():
    config = proxy_config({'rs_list': SERVER + ':2881'})

    assert config['rs_list'] == SERVER + ':2881'
    assert config['obproxy_config_server_url'] == ''
    assert config['vip_port'] == ''
    assert config['log_dir_size_threshold'] == '64GB'


def test_explicit_config_server_url_and_server_port_override():
    url = 'http://192.0.2.2:8080/services?Action=GetObProxyConfig'
    config = proxy_config({'obproxy_config_server_url': url, 'vip_port': '2883'},
                          {'vip_port': '3883'})

    assert config['obproxy_config_server_url'] == url
    assert config['vip_port'] == 3883


@pytest.mark.parametrize('key,value', [
    ('obproxy_config_server_url', ''),
    ('obproxy_config_server_url', '://'),
    ('vip_port', ''),
    ('vip_port', 'invalid'),
])
def test_invalid_explicit_value_is_rejected(key, value):
    with pytest.raises(Exception, match=key):
        proxy_config({'rs_list': SERVER + ':2881', key: value})


def test_seekdb_disabled_timeout_default():
    config = read_server_config('seekdb', Path('seekdb/1.4.0'), {})
    assert config['debug_sync_timeout'] == '0'


def test_oms_default_and_configured_ports_are_integers():
    config = read_server_config('oms', Path('oms/1.0.0'), {'sshd_server_port': '2222'})
    assert config['ghana_server_port'] == 8090
    assert config['sshd_server_port'] == 2222
