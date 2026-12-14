"""Physical quantity restrictions shared by retail and warehouse sales."""


def sale_quantity_rules(product, *, packages=None):
    """None allows loose units. An empty list means no whole pack is available."""
    sizes = None
    if not product.break_box_allowed:
        if packages is None:
            packages = list(product.packages.all())
        if product.pick_policy == "AUX_ONLY" or packages:
            sizes = [p.qty_in_base for p in packages if p.is_active and p.qty_in_base > 1]
    return {"serial_control": product.serial_control, "whole_package_sizes": sizes}


def whole_packages_only(product):
    return sale_quantity_rules(product)["whole_package_sizes"] is not None


def sale_quantity_error(base_qty, *, serial_control, whole_package_sizes, package_size=None):
    """Validate a line before rounding or combining it with other lines."""
    if serial_control and base_qty % 1:
        return "序列号商品必须按整件销售。"
    if whole_package_sizes is not None:
        # POS supplies base units. An explicit sales unit must itself be whole,
        # even if the same number of pieces would fill another, smaller package.
        if not any(
            base_qty % size == 0 and (package_size is None or size == package_size)
            for size in whole_package_sizes
        ):
            return "该商品禁止拆箱，必须按整箱数量购买。"
    return ""
