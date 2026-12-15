"""Publish engineering controls and compile incidental contour stations into geometry."""
import ast
import math

from dimension_controls import ordered_variables, simplify_ast
from engine.param_builder import eval_expr


_CONST_FUNCS = {
    'sin': lambda d: math.sin(math.radians(d)),
    'cos': lambda d: math.cos(math.radians(d)),
    'tan': lambda d: math.tan(math.radians(d)),
    'sqrt': math.sqrt,
    'abs': abs,
}


def _eval_const_node(node):
    if isinstance(node, ast.Constant):
        return float(node.value)
    if isinstance(node, ast.Name) and node.id == 'pi':
        return math.pi
    if isinstance(node, ast.UnaryOp):
        v = _eval_const_node(node.operand)
        if isinstance(node.op, ast.USub):
            return -v
        if isinstance(node.op, ast.UAdd):
            return +v
    if isinstance(node, ast.BinOp):
        l = _eval_const_node(node.left)
        r = _eval_const_node(node.right)
        op = node.op
        if isinstance(op, ast.Add):
            return l + r
        if isinstance(op, ast.Sub):
            return l - r
        if isinstance(op, ast.Mult):
            return l * r
        if isinstance(op, ast.Div):
            return l / r
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _CONST_FUNCS and len(node.args) == 1:
        return float(_CONST_FUNCS[node.func.id](_eval_const_node(node.args[0])))
    return eval_expr(ast.unparse(node), {})


def _fold_expr(node, substitutions, variables):
    """Fold hidden parameters and constant subtrees in a single bottom-up pass."""
    if isinstance(node, ast.Constant):
        return node, False
    if isinstance(node, ast.Name):
        if node.id in substitutions:
            return substitutions[node.id]
        if node.id == 'pi':
            return node, False
        return node, node.id in variables
    if isinstance(node, ast.UnaryOp):
        operand, live = _fold_expr(node.operand, substitutions, variables)
        if not live:
            val = _eval_const_node(operand)
            if isinstance(node.op, ast.USub):
                return ast.Constant(-val), False
            if isinstance(node.op, ast.UAdd):
                return ast.Constant(+val), False
        return ast.UnaryOp(node.op, operand), live
    if isinstance(node, ast.BinOp):
        left, l_live = _fold_expr(node.left, substitutions, variables)
        right, r_live = _fold_expr(node.right, substitutions, variables)
        if not l_live and not r_live:
            lv = _eval_const_node(left)
            rv = _eval_const_node(right)
            op = node.op
            if isinstance(op, ast.Add):
                return ast.Constant(lv + rv), False
            if isinstance(op, ast.Sub):
                return ast.Constant(lv - rv), False
            if isinstance(op, ast.Mult):
                return ast.Constant(lv * rv), False
            if isinstance(op, ast.Div):
                return ast.Constant(lv / rv), False
        return ast.BinOp(left, node.op, right), True
    if isinstance(node, ast.Call):
        args = []
        any_live = False
        for arg in node.args:
            folded_arg, live = _fold_expr(arg, substitutions, variables)
            args.append(folded_arg)
            any_live = any_live or live
        if not any_live and isinstance(node.func, ast.Name) and node.func.id in _CONST_FUNCS and len(args) == 1:
            return ast.Constant(float(_CONST_FUNCS[node.func.id](_eval_const_node(args[0])))), False
        return ast.Call(node.func, args, []), any_live
    return node, False


def _depends_on_control(node, variables):
    return any(isinstance(part, ast.Name) and part.id in variables for part in ast.walk(node))


def restrict_to_design_controls(builder, coverage, mutations):
    """Retain source-backed design degrees of freedom in an annotated automatic drawing."""
    callouts = coverage.get('sourceCallouts', ())
    extra_recipe = [
        name for profile in coverage.get('profiles', ())
        for name in profile.get('parameters', ())
    ] + [
        name for item in coverage.get('bound', ()) if item.get('view')
        for name in (*item.get('parameters', ()), *item.get('steps', ()))
    ]
    design = list(dict.fromkeys([
        *(name for callout in callouts if not callout.get('referenceOnly')
          for name in ([callout['directControl']] if callout.get('directControl')
                       else callout.get('parameters', [callout['parameter']]))),
        *extra_recipe,
    ]))
    if not design:
        return None

    keep = set(design)
    for name in design:
        record = builder.tol_vars.get(name)
        if record:
            keep.add('Tol_State')
            for field in ('nom_var', 'es_var', 'ei_var', 'min_var', 'max_var'):
                if record.get(field):
                    keep.add(record[field])

    hidden = {}
    published, audit = [], []
    for row in ordered_variables(builder.vars_list):
        name = row['name']
        if row.get('expr'):
            raw_form, raw_live = _fold_expr(ast.parse(row['expr'], mode='eval').body, hidden, keep)
            form = simplify_ast(raw_form) if raw_live else raw_form
            live = _depends_on_control(form, keep) if raw_live else False
        else:
            form, live = ast.Constant(row['value']), False
        if name in keep:
            published.append({**row, **({'expr': ast.unparse(form)} if row.get('expr') else {})})
        else:
            hidden[name] = (form, live)
            audit.append(dict(name=name, value=builder.env[name],
                              expr=ast.unparse(form) if live else None))

    rewrite_cache = {}
    eval_cache = {}

    def rewrite(text):
        cached = rewrite_cache.get(text)
        if cached is not None:
            return cached
        raw_form, raw_live = _fold_expr(ast.parse(text, mode='eval').body, hidden, keep)
        form = simplify_ast(raw_form) if raw_live else raw_form
        live = _depends_on_control(form, keep) if raw_live else False
        out = (ast.unparse(form), live)
        rewrite_cache[text] = out
        return out

    def compile_coordinate(row, expression, value, guide=False):
        expr = row.get(expression)
        if not expr:
            return False
        result, live = rewrite(expr)
        if guide:
            # The guide's seed and DIMASSOC snap points must agree on import.
            row[expression] = result
        else:
            val = eval_cache.get(expr)
            if val is None:
                val = eval_expr(expr, builder.env)
                eval_cache[expr] = val
            row[value] = val
            row[expression] = result if live else None
        return live

    # Put both fixed and driven vertices at the solved nominal geometry
    # before importing DXF. AutoCAD fixes a free vertex at its current point.
    rows_by_handle = {}
    for row in builder.bind_vertices:
        guide = row.get('dimensionGuide', False)
        x = compile_coordinate(row, 'fx', 'vx', guide)
        y = compile_coordinate(row, 'fy', 'vy', guide)
        rows_by_handle.setdefault(row['handle'], []).append((row, x or y or guide))
    fixed = []
    vertices = []
    for handle, rows in rows_by_handle.items():
        entity = builder.doc.entitydb[handle]
        for row, _ in rows:
            if row.get('dimensionGuide'):
                continue
            index = row['edge'] + row['endpoint']
            x, y = row['ax'] + row['vx'], row['ay'] + row['vy']
            if entity.dxftype() == 'LWPOLYLINE':
                entity[index] = (x, y, *entity[index][2:])
            else:
                attr = 'start' if index == 0 else 'end'
                setattr(entity.dxf, attr, (x, y, getattr(entity.dxf, attr).z))
        if any(live for _, live in rows):
            vertices.extend(row for row, _ in rows)
        elif entity.dxf.layer in ('PARAM_OUTLINE', 'PARAM_THIN') and not any(row.get('auxiliaryGeometry') for row, _ in rows):
            fixed.append(handle)

    circles = []
    for row in builder.bind_circles:
        center_x = compile_coordinate(row, 'cx_expr', 'cx_val')
        center_y = compile_coordinate(row, 'cy_expr', 'cy_val')
        row['dia_val'] = eval_expr(row['dia_expr'], builder.env)
        row['dia_expr'], diameter = rewrite(row['dia_expr'])
        entity = builder.doc.entitydb[row['handle']]
        entity.dxf.center = (row['ax']+row['cx_val'], row['ay']+row['cy_val'], entity.dxf.center.z)
        entity.dxf.radius = row['dia_val']/2
        if center_x or center_y or diameter:
            circles.append(row)
        elif entity.dxf.layer in ('PARAM_OUTLINE', 'PARAM_THIN'):
            fixed.append(row['handle'])

    for row in callouts:
        if row.get('projection'):
            row['projection'], _ = rewrite(row['projection'])
    builder.vars_list = published
    builder.audit_vars = audit
    builder.bind_vertices = vertices
    builder.bind_circles = circles
    coverage['designParameterScope'] = dict(designDimensions=len(design), foldedAuxiliaryParameters=len(audit),
                                            fixedContourObjects=len(fixed))
    builder.fixed_outline_handles = fixed
    chunk_long_polylines(builder, coverage, max_verts=14)
    return design, {name: value for name, value in mutations.items() if name in keep}


def chunk_long_polylines(builder, coverage, max_verts=14):
    """Split long driven non-arc LWPOLYLINEs into connected <=max_verts chunks.

    AutoCAD's 2D constraint solver scales super-linearly with vertices per
    Assoc2dConstraintGroup and cannot split one entity across groups. Dividing
    long driven polylines into connected chunks sharing exact endpoint formulas
    preserves 0.000 mm nominal and mutated geometry while accelerating PARAMBUILD.
    """
    protected = set(builder.fixed_outline_handles)
    for hspec in builder.hatches:
        protected.update(hspec.get('outer_handles', ()))
        protected.update(hspec.get('island_handles', ()))
    for bmodel in coverage.get('boreModels', ()):
        for wall in bmodel.get('walls', ()):
            for side in ('lower', 'upper'):
                if wall.get(side):
                    protected.add(wall[side][0])
    for _, group in builder.doc.groups:
        for ent in group:
            if hasattr(ent, 'dxf'):
                protected.add(ent.dxf.handle)

    by_handle = {}
    for row in builder.bind_vertices:
        by_handle.setdefault(row['handle'], []).append(row)

    new_vertices = []
    handle_chunks = {}
    vert_remap = {}
    targets_meta = builder.metadata.get('geometry_targets', {})

    for handle, rows in by_handle.items():
        ent = builder.doc.entitydb.get(handle)
        if (ent is None or not ent.is_alive or ent.dxftype() != 'LWPOLYLINE' or ent.has_arc
                or handle in protected or len(rows) <= max_verts
                or any(r.get('dimensionGuide') or r.get('auxiliaryGeometry') for r in rows)):
            new_vertices.extend(rows)
            continue

        pts = list(ent.get_points('xy'))
        n = len(pts)
        row_by_v = {r['edge'] + r['endpoint']: r for r in rows}
        if len(row_by_v) != n:
            new_vertices.extend(rows)
            continue

        closed = bool(ent.closed)
        total_edges = n if closed else n - 1
        step = max(4, max_verts - 1)
        attribs = {'layer': ent.dxf.layer, 'lineweight': ent.dxf.get('lineweight', -1)}
        for attr in ('color', 'true_color', 'linetype', 'invisible'):
            if ent.dxf.hasattr(attr):
                attribs[attr] = ent.dxf.get(attr)

        chunks = []
        for s in range(0, total_edges, step):
            e = min(s + step, total_edges)
            v_indices = [k % n for k in range(s, e + 1)]
            chunk_pts = [pts[k] for k in v_indices]
            pl = builder.msp.add_lwpolyline(chunk_pts, close=False, dxfattribs=attribs)
            nh = pl.dxf.handle
            chunks.append(nh)
            m = len(v_indices)
            for ci, orig_vi in enumerate(v_indices):
                orig = row_by_v[orig_vi]
                nr = dict(orig)
                nr['handle'] = nh
                if ci < m - 1:
                    nr['edge'] = ci
                    nr['endpoint'] = 0
                else:
                    nr['edge'] = m - 2
                    nr['endpoint'] = 1
                new_vertices.append(nr)
                vert_remap.setdefault((handle, orig_vi), (nh, ci))
        builder.msp.delete_entity(ent)
        handle_chunks[handle] = chunks
        if handle in targets_meta:
            meta_copy = targets_meta.pop(handle)
            for nh in chunks:
                targets_meta[nh] = dict(meta_copy)

    if not handle_chunks:
        return

    builder.bind_vertices = new_vertices

    def _remap_point_ref(ref):
        h, idx = ref[0], ref[1]
        return vert_remap.get((h, idx), (h, idx))

    def _remap_seg_ref(ref):
        if isinstance(ref, (list, tuple)) and len(ref) == 3 and isinstance(ref[0], str):
            h, i, j = ref
            if h not in handle_chunks:
                return ref
            a = _remap_point_ref((h, i))
            b = _remap_point_ref((h, j))
            return (a[0], a[1], b[1]) if a[0] == b[0] else (a, b)
        (h0, i0), (h1, i1) = ref
        return (_remap_point_ref((h0, i0)), _remap_point_ref((h1, i1)))

    for row in coverage.get('discovered', ()):
        if row.get('handles'):
            updated = []
            for h in row['handles']:
                updated.extend(handle_chunks.get(h, (h,)))
            row['handles'] = updated
        if row.get('angles'):
            for aname, refs in row['angles'].items():
                row['angles'][aname] = [list(_remap_point_ref(r)) for r in refs]

    for item in coverage.get('bound', ()):
        h = item.get('handle')
        if h in handle_chunks:
            item['handles'] = list(handle_chunks[h])
            item['handle'] = handle_chunks[h][0]

    for model in coverage.get('angleModels', ()):
        if model.get('vertexRefs'):
            model['vertexRefs'] = [_remap_seg_ref(ref) for ref in model['vertexRefs']]
        if model.get('handles'):
            updated = []
            for h in model['handles']:
                updated.extend(handle_chunks.get(h, (h,)))
            model['handles'] = updated

    for lk in coverage.get('linkageGraph', {}).get('links', ()):
        th = lk.get('targetHandle')
        if th:
            parts = []
            for h in th.split(','):
                if h in handle_chunks:
                    parts.extend(handle_chunks[h])
                elif h:
                    parts.append(h)
            lk['targetHandle'] = ','.join(parts)
