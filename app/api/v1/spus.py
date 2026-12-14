"""SPU（顶层分类）端点

创建用 spu.create（操作员可新增），修改与删除用 spu.update。
"""
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, status

from ...auth.access import SPU_CREATE, SPU_UPDATE, require_action
from ...schemas import SpuCreate, SpuList, SpuOut, SpuPatch
from ...service import spus
from ..deps import require_shop

router = APIRouter(prefix="/spus", tags=["SPU"])
ShopDep = Annotated[int, Depends(require_shop)]
Creator = Annotated[object, Depends(require_action(SPU_CREATE))]
Editor = Annotated[object, Depends(require_action(SPU_UPDATE))]


@router.post("", status_code=status.HTTP_201_CREATED, response_model=SpuOut,
             summary="创建 SPU")
def create_spu(shop_id: ShopDep, body: SpuCreate, _: Creator):
    return spus.create_spu(shop_id, body.name, body.values)


@router.get("", response_model=SpuList, summary="SPU 列表（含 SKU 计数）")
def list_spus(shop_id: ShopDep):
    return spus.list_spus(shop_id)


@router.get("/{spu_id}", response_model=SpuOut, summary="查看 SPU 详情")
def get_spu(shop_id: ShopDep, spu_id: int):
    return spus.get_spu(shop_id, spu_id)


@router.patch("/{spu_id}", response_model=SpuOut, summary="修改 SPU 名称与属性值")
def update_spu(shop_id: ShopDep, spu_id: int, body: SpuPatch, _: Editor):
    return spus.update_spu(shop_id, spu_id, body)


@router.delete("/{spu_id}", response_model=None, summary="删除 SPU（仅限其下已无单品）")
def delete_spu(shop_id: ShopDep, spu_id: int, _: Editor,
               confirm: bool = Query(default=False,
                                     description="必须显式传 true 才会执行删除")) -> Any:
    """删除其下已无任何 SKU 的 SPU。仍有单品时返回 409 SPU_HAS_ITEMS。"""
    return spus.delete_spu(shop_id, spu_id, confirm)
