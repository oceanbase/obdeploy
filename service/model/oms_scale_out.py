# coding: utf-8

from typing import Any, Dict, List, Optional

from pydantic import BaseModel
from fastapi import Body


class ScaleOutSpec(BaseModel):
    spec: Dict[str, Any] = Body(..., description='Normalized OMS scale-out component spec')
    check_id: Optional[str] = Body(None, description='Precheck ID accepted for execution')
    topology_version: Optional[str] = Body(None, description='Topology digest from the accepted precheck')


class ScaleOutPrecheckRequest(BaseModel):
    spec: Dict[str, Any] = Body(..., description='Normalized OMS scale-out component spec')


class ScaleOutResumeRequest(BaseModel):
    expected_revision: int = Body(..., description='Expected operation revision')


class ScaleOutClosePreviewRequest(BaseModel):
    expected_revision: int = Body(..., description='Expected operation revision')
    keep_regions: List[int] = Body(..., description='Region codes to retain')


class ScaleOutCloseRequest(ScaleOutClosePreviewRequest):
    final_topology_digest: str = Body(..., description='Final topology digest from close-preview')
    change_ref: str = Body(..., description='Change ticket reference')
