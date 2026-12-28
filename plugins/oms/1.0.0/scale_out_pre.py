# coding: utf-8

from __future__ import absolute_import, division, print_function

from oms_scale_out import OmsScaleOutCoordinator


def oms_scale_out_precheck(plugin_context, *args, **kwargs):
    coordinator = OmsScaleOutCoordinator(
        plugin_context.obd,
        plugin_context.deploy_config,
        plugin_context.cluster_config.name,
    )
    result = coordinator.precheck(
        plugin_context.get_variable('target_topology'),
        plugin_context.get_variable('scale_out_spec'),
    )
    if result['result'] != 'SUCCESS':
        plugin_context.stdio.error('OMS scale-out precheck failed.')
        return plugin_context.return_false(precheck_result=result)
    return plugin_context.return_true(precheck_result=result)
