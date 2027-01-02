"""配置对话框填充校验:逐字段校验、坏值不覆盖控件现值、不静默钳制。

setValue 对 NaN/字符串会抛错中断半填充、对越界值静默钳制到边界,
保存后默认值/边界值覆盖真实配置。填充路径统一走这里:合法才 set,
非法返回 False 由调用方收集错误、明示并禁止保存。
"""
import math


def valid_spin_value(widget, value):
    """value 对 spin/slider 控件是否合法:非 bool 有限数值,
    整数控件须整数值,且在 [minimum, maximum] 内(不钳制)。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    f = float(value)
    if not math.isfinite(f):
        return False
    # QSpinBox/QSlider 的 value() 为 int;QDoubleSpinBox 为 float
    try:
        current = widget.value()
    except Exception:
        return False
    if isinstance(current, int) and not isinstance(current, bool) \
            and not f.is_integer():
        return False
    try:
        lo, hi = widget.minimum(), widget.maximum()
    except Exception:
        return False
    return lo <= f <= hi


def set_spin_validated(widget, value) -> bool:
    if not valid_spin_value(widget, value):
        return False
    widget.setValue(int(value) if isinstance(widget.value(), int)
                    else float(value))
    return True


def set_check_validated(widget, value) -> bool:
    from core.bool_parsing import strict_bool, is_valid_bool_value
    if not is_valid_bool_value(value):
        return False
    widget.setChecked(strict_bool(value))
    return True


def fill_spin_fields(fields):
    """fields: [(label, widget, section_dict, key)] 逐字段填充。

    缺失键/坏值记入错误列表且不改控件现值,其余字段继续填充。
    返回错误 label 列表。
    """
    errors = []
    for label, widget, section, key in fields:
        if not isinstance(section, dict) or key not in section:
            errors.append(label)
            continue
        if not set_spin_validated(widget, section[key]):
            errors.append(label)
    return errors
