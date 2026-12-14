"""Publish engineering controls and compile incidental contour stations into geometry."""
import ast

from dimension_controls import simplify_ast
from engine.param_builder import eval_expr


class FoldExpression(ast.NodeTransformer):
    def __init__(self, substitutions, variables):
        self.substitutions = substitutions
        self.variables = variables

    def visit_Name(self, node):
        return self.substitutions.get(node.id, node)

    def generic_visit(self, node):
        node = super().generic_visit(node)
        if isinstance(node, (ast.BinOp, ast.UnaryOp, ast.Call)) and not self.depends_on_control(node):
            return ast.Constant(eval_expr(ast.unparse(node), {}))
        return node

    def depends_on_control(self, node):
        return any(isinstance(part, ast.Name) and part.id in self.variables for part in ast.walk(node))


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
    folded = FoldExpression(hidden, keep)
    published, audit = [], []
    for row in builder.vars_list:
        name = row['name']
        form = simplify_ast(folded.visit(ast.parse(row['expr'], mode='eval').body)) if row.get('expr') else ast.Constant(row['value'])
        if name in keep:
            published.append({**row, **({'expr': ast.unparse(form)} if row.get('expr') else {})})
        else:
            hidden[name] = form
            audit.append(dict(name=name, value=builder.env[name],
                              expr=ast.unparse(form) if folded.depends_on_control(form) else None))

    def rewrite(text):
        form = simplify_ast(folded.visit(ast.parse(text, mode='eval').body))
        return ast.unparse(form), folded.depends_on_control(form)

    def compile_coordinate(row, expression, value, guide=False):
        if not row.get(expression):
            return False
        result, live = rewrite(row[expression])
        if guide:
            # The guide's seed and DIMASSOC snap points must agree on import.
            row[expression] = result
        else:
            row[value] = eval_expr(row[expression], builder.env)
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
    return design, {name: value for name, value in mutations.items() if name in keep}
