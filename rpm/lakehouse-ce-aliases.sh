#!/bin/sh
# Install canonical CE component views into an isolated OBD staging tree.
set -eu
stage_root=$1

link_component() {
    tree=$1
    component=$2
    source_component=$3
    source_path="$stage_root/$tree/$source_component"
    target_path="$stage_root/$tree/$component"
    if [ ! -d "$source_path" ]; then
        echo "Missing component source: $source_path" >&2
        return 1
    fi
    if [ -L "$target_path" ] && [ "$(readlink "$target_path")" = "$source_component" ]; then
        return 0
    fi
    if [ -e "$target_path" ] || [ -L "$target_path" ]; then
        echo "Refusing to replace component: $target_path" >&2
        return 1
    fi
    ln -s "$source_component" "$target_path"
}

link_component plugins oceanbase.ai-ce oceanbase
link_component plugins oceanbase.ai-ce-libs oceanbase-libs
link_component plugins oblogservice-ce oblogservice
link_component workflows oceanbase.ai-ce oceanbase
link_component workflows oblogservice-ce oblogservice
link_component config_parser oceanbase.ai-ce oceanbase
link_component optimize oceanbase.ai-ce oceanbase.ai

# OceanSeek is the renamed open-source lakehouse RPM; retain legacy views.
link_component plugins oceanseek oceanbase
link_component plugins oceanseek-libs oceanbase-libs
link_component workflows oceanseek oceanbase
link_component config_parser oceanseek oceanbase
link_component optimize oceanseek oceanbase.ai
