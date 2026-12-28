# coding: utf-8

from __future__ import absolute_import, division, print_function

from const import STAGE_FIRST


def scale_out_pre(plugin_context, workflow, *args, **kwargs):
    workflow.add(STAGE_FIRST, 'oms_scale_out_precheck')
    return plugin_context.return_true()
