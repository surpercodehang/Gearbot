"""Distinguish a measured part or process boundary from construction geometry."""

DESIGN_TARGETS = {'part', 'process'}
ROLES = DESIGN_TARGETS | {'projection', 'guide'}


def classify_entity(entity, metadata):
    layer = entity.dxf.layer.casefold()
    if entity.dxf.get('invisible', 0) or layer in {'defpoints', 'param_dim', 'param_center'}:
        return 'guide'
    if entity.doc and entity.dxf.layer in entity.doc.layers:
        settings = entity.doc.layers.get(entity.dxf.layer)
        if settings.is_off() or settings.is_frozen():
            return 'guide'
    entry = metadata.get('geometry_targets', {}).get(entity.dxf.handle, {})
    if 'role' in entry:
        return entry['role']
    view = metadata.get('views', {}).get(entry.get('view'), {})
    if view.get('projection', {}).get('role') == 'chart':
        return 'process'
    return {'param_outline': 'part', 'param_thin': 'projection'}.get(layer, 'guide')


def register_target(builder, handle, view, declaration):
    entry = {'view': view}
    if 'geometry_role' in declaration:
        role = declaration['geometry_role']
        if role not in ROLES:
            raise ValueError(f'视图 {view} 的 geometry_role 无效：{role}')
        entry['role'] = role
    builder.metadata.setdefault('geometry_targets', {})[handle] = entry
