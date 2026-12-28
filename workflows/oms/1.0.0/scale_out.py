# coding: utf-8

from __future__ import absolute_import, division, print_function

from const import STAGE_FIRST, STAGE_SECOND, STAGE_THIRD


def scale_out(plugin_context, workflow, *args, **kwargs):
    workflow.add(STAGE_FIRST, 'oms_scale_out_generate_region_configs')
    workflow.add(STAGE_SECOND, 'oms_scale_out_distribute_and_start', 'oms_scale_out_start_target')
    workflow.add(STAGE_THIRD, 'oms_scale_out_verify_and_commit')
    return plugin_context.return_true()
