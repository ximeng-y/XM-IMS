"""自定义字段端点

读取保留给授权店铺内的用户（创建表单需要属性元数据）；全部写操作只允许
root/admin（field.manage）。
"""
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Response, status

from ...auth.access import FIELD_MANAGE, require_action
from ...schemas import (FieldCreate, FieldConvert, FieldFormulaIn, FieldList, FieldOut,
                        FieldRename, FieldWriteOut)
from ...service import fields
from ..deps import require_shop

router = APIRouter(prefix="/fields", tags=["自定义字段"])
ShopDep = Annotated[int, Depends(require_shop)]
Manager = Annotated[object, Depends(require_action(FIELD_MANAGE))]


@router.post("", response_model=FieldWriteOut, summary="创建自定义字段（普通或数学计算）")
def create_field(shop_id: ShopDep, body: FieldCreate, response: Response, _: Manager):
    """创建自定义字段；与系统字段（ID/名称/库存数量/SPU ID/SPU 名称）重名返回 409。

    不带 formula 时按普通字段创建，保持原有行为：返回 201，字段可手填值。
    带 formula 时创建数学计算字段：type 为结果类型（int/decimal/percent）、scale 为显示位数
    （结果类型为整数时只能是省略或 0，否则 400 SCALE_NOT_APPLICABLE），公式的语法、引用与
    循环引用一并校验；dry_run=true 只校验并预览（返回 200，不分配 ID）。
    """
    if body.dry_run:
        response.status_code = status.HTTP_200_OK
    else:
        response.status_code = status.HTTP_201_CREATED
    return fields.create_field(shop_id, body)


@router.get("", response_model=FieldList, summary="字段列表（按 SKU/SPU 归属）")
def list_fields(
        shop_id: ShopDep,
        target: Literal["sku", "spu"] = Query(
            default="sku", description="属性归属；省略时保持原 SKU 列表行为")):
    return fields.list_fields(shop_id, target)


@router.patch("/{field_id}", response_model=FieldOut, summary="字段改名（数据不动）")
def rename_field(shop_id: ShopDep, field_id: int, body: FieldRename, _: Manager):
    """改名不影响公式引用：公式按 sync_uid 引用字段，界面重新读取元数据后显示新名称。"""
    return fields.rename_field(shop_id, field_id, body.name)


@router.put("/{field_id}/formula", response_model=FieldWriteOut,
            summary="更新计算字段的公式与结果格式")
def update_formula(shop_id: ShopDep, field_id: int, body: FieldFormulaIn, _: Manager):
    """完整提交 formula/type/scale/allow_negative，整体替换该计算字段的定义。

    仅计算字段可用（普通字段返回 409 FORMULA_NOT_COMPUTED）；普通字段与计算字段不能互转。
    结果类型可为整数／小数／百分比；结果类型为整数时 scale 只能省略或传 0（否则 400
    SCALE_NOT_APPLICABLE），小数与百分比省略 scale 则沿用当前显示位数。
    提交与现值完全相同的定义不会重复写审计。dry_run=true 只校验，不落库；统一返回 200。
    """
    return fields.update_formula(shop_id, field_id, body)


@router.post("/{field_id}/convert", response_model=None, summary="转换字段结构")
def convert_field(shop_id: ShopDep, field_id: int, body: FieldConvert, _: Manager) -> Any:
    """转换字段结构，返回转换报告：
    SKU 字段返回 affected_items，
    samples: [{item_id, item_name, old, new}]，其中 item_id 为单品标识
    「SPU 号-组内序号」（如 1-2）；SPU 字段返回 affected_spus 和
    samples: [{spu_id, spu_name, old, new}]。

    - string/bool 与其他类型互转需 confirm_clear=true（清空全部值）；
      dry_run=true 时只返回 {requires_clear, affected_*, samples} 作为预览，
      不要求 confirm_clear
    - 有损转换必须带 rounding（ceil/floor/round），缺失返回 400 ROUNDING_REQUIRED
    - dry_run=true 只返回报告不落库
    """
    return fields.convert_field(shop_id, field_id, body.new_type, body.new_scale,
                                body.new_allow_negative, body.rounding,
                                body.confirm_clear, body.dry_run)


@router.delete("/{field_id}", response_model=None, summary="删除字段")
def delete_field(shop_id: ShopDep, field_id: int, _: Manager,
                 confirm: bool = Query(default=False,
                                       description="必须显式传 true 才会执行删除")) -> Any:
    """删除自定义字段及其全部值（级联），返回 {deleted, field, deleted_values}"""
    return fields.delete_field(shop_id, field_id, confirm)
