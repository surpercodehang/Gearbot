"""Drive verified source sizes through the constraints of the measured part."""
import ast
from collections import defaultdict
import math
import re

from ezdxf.math import Vec2

from engine.param_builder import eval_expr, fmt_num


IDENTIFIER = re.compile(r'[A-Za-z_]\w*')


def affine_controls(expr, builder, eligible):
    """Find the independent, essentially unit station controls in a projection."""
    baseline = eval_expr(expr, builder.env)
    rows = {row['name']: row for row in builder.vars_list}
    controls = []
    for name in dict.fromkeys(IDENTIFIER.findall(expr)):
        if name not in eligible or 'expr' in rows[name]:
            continue
        start = builder.env[name]
        up = eval_expr(expr, {**builder.env, name:start+.25})
        down = eval_expr(expr, {**builder.env, name:start-.25})
        coefficient = (up-down)*2
        if abs(coefficient)>=.045 and abs(up+down-2*baseline)<2e-6:
            controls.append((name,coefficient))
    return controls


def without_control(expr, control):
    return IDENTIFIER.sub(lambda match:'0' if match[0]==control else match[0],expr)


def substitute_control(expr, control, value):
    return IDENTIFIER.sub(lambda match:value if match[0]==control else match[0],expr)


def _num_node(value):
    value = float(value)
    if abs(value) < 1e-12:
        value = 0.0
    if value < 0:
        return ast.UnaryOp(ast.USub(), ast.Constant(float(fmt_num(-value))))
    return ast.Constant(float(fmt_num(value)))


def _linear_to_ast(const, terms):
    parts = []
    if abs(const) >= 1e-11:
        parts.append((const, None))
    for _, (coef, node) in terms.items():
        if abs(coef) >= 1e-11:
            parts.append((coef, node))
    if not parts:
        return ast.Constant(0.0)
    def make_term(coef, node):
        if node is None:
            return _num_node(coef)
        if abs(coef - 1.0) < 1e-11:
            return node
        if abs(coef + 1.0) < 1e-11:
            return ast.UnaryOp(ast.USub(), node)
        return ast.BinOp(_num_node(coef), ast.Mult(), node)
    acc = make_term(*parts[0])
    for coef, node in parts[1:]:
        if coef < 0:
            acc = ast.BinOp(acc, ast.Sub(), make_term(-coef, node))
        else:
            acc = ast.BinOp(acc, ast.Add(), make_term(coef, node))
    return acc


def _to_linear(node):
    if isinstance(node, ast.Constant):
        return float(node.value), {}
    if isinstance(node, ast.Name):
        return 0.0, {node.id: (1.0, node)}
    if isinstance(node, ast.UnaryOp):
        c, t = _to_linear(node.operand)
        if isinstance(node.op, ast.USub):
            return -c, {k: (-v, n) for k, (v, n) in t.items()}
        return c, t
    if isinstance(node, ast.BinOp):
        ca, ta = _to_linear(node.left)
        cb, tb = _to_linear(node.right)
        if isinstance(node.op, ast.Add):
            out = dict(ta)
            for k, (v, n) in tb.items():
                nv = out[k][0] + v if k in out else v
                if abs(nv) < 1e-11:
                    out.pop(k, None)
                else:
                    out[k] = (nv, n)
            return ca + cb, out
        if isinstance(node.op, ast.Sub):
            out = dict(ta)
            for k, (v, n) in tb.items():
                nv = out[k][0] - v if k in out else -v
                if abs(nv) < 1e-11:
                    out.pop(k, None)
                else:
                    out[k] = (nv, n)
            return ca - cb, out
        if isinstance(node.op, ast.Mult):
            if not ta:
                return ca * cb, {k: (ca * v, n) for k, (v, n) in tb.items()}
            if not tb:
                return ca * cb, {k: (cb * v, n) for k, (v, n) in ta.items()}
            if len(ta) == 1 and len(tb) == 1 and abs(ca) < 1e-11 and abs(cb) < 1e-11:
                (_, (va, na)), (_, (vb, nb)) = next(iter(ta.items())), next(iter(tb.items()))
                prod = ast.BinOp(na, ast.Mult(), nb)
                key = ast.unparse(prod)
                return 0.0, {key: (va * vb, prod)}
            la, lb = _linear_to_ast(ca, ta), _linear_to_ast(cb, tb)
            prod = ast.BinOp(la, ast.Mult(), lb)
            return 0.0, {ast.unparse(prod): (1.0, prod)}
        if isinstance(node.op, ast.Div):
            if not tb and abs(cb) >= 1e-15:
                return ca / cb, {k: (v / cb, n) for k, (v, n) in ta.items()}
            la, lb = _linear_to_ast(ca, ta), _linear_to_ast(cb, tb)
            quot = ast.BinOp(la, ast.Div(), lb)
            return 0.0, {ast.unparse(quot): (1.0, quot)}
    if isinstance(node, ast.Call):
        ca, ta = _to_linear(node.args[0])
        if not ta:
            val = eval_expr(ast.unparse(ast.Call(node.func, [_num_node(ca)], [])), {})
            return val, {}
        call = ast.Call(node.func, [_linear_to_ast(ca, ta)], [])
        return 0.0, {ast.unparse(call): (1.0, call)}
    return 0.0, {ast.unparse(node): (1.0, node)}


def simplify_ast(node):
    c, t = _to_linear(node)
    return _linear_to_ast(c, t)


def simplify_expr(expr):
    return ast.unparse(simplify_ast(ast.parse(str(expr), mode='eval').body))


def _split_affine_ast(node, var):
    """Decompose an AST affine in `var` into (const_ast, coeff_ast) such that node == const + coeff * var."""
    if isinstance(node, ast.Constant):
        return node, ast.Constant(0.0)
    if isinstance(node, ast.Name):
        if node.id == var:
            return ast.Constant(0.0), ast.Constant(1.0)
        return node, ast.Constant(0.0)
    if isinstance(node, ast.UnaryOp):
        c0, c1 = _split_affine_ast(node.operand, var)
        if c0 is None:
            return None, None
        if isinstance(node.op, ast.USub):
            return ast.UnaryOp(ast.USub(), c0), ast.UnaryOp(ast.USub(), c1)
        return c0, c1
    if isinstance(node, ast.BinOp):
        a0, a1 = _split_affine_ast(node.left, var)
        b0, b1 = _split_affine_ast(node.right, var)
        if a0 is None or b0 is None:
            return None, None
        if isinstance(node.op, ast.Add):
            return ast.BinOp(a0, ast.Add(), b0), ast.BinOp(a1, ast.Add(), b1)
        if isinstance(node.op, ast.Sub):
            return ast.BinOp(a0, ast.Sub(), b0), ast.BinOp(a1, ast.Sub(), b1)
        if isinstance(node.op, ast.Mult):
            a1_z = isinstance(a1, ast.Constant) and a1.value == 0
            b1_z = isinstance(b1, ast.Constant) and b1.value == 0
            if a1_z:
                return ast.BinOp(a0, ast.Mult(), b0), ast.BinOp(a0, ast.Mult(), b1)
            if b1_z:
                return ast.BinOp(a0, ast.Mult(), b0), ast.BinOp(a1, ast.Mult(), b0)
        if isinstance(node.op, ast.Div):
            b1_z = isinstance(b1, ast.Constant) and b1.value == 0
            if b1_z:
                return ast.BinOp(a0, ast.Div(), b0), ast.BinOp(a1, ast.Div(), b0)
    if isinstance(node, ast.Call):
        if any(isinstance(p, ast.Name) and p.id == var for p in ast.walk(node)):
            return None, None
        return node, ast.Constant(0.0)
    return None, None


def solve_affine_control(expr, builder, control, target_name, weight):
    """Solve an affine expression for `control`, preserving symbolic slopes when needed."""
    tree = ast.parse(str(expr), mode='eval').body
    c0_ast, c1_ast = _split_affine_ast(tree, control)
    if c0_ast is not None and c1_ast is not None:
        c0_s = simplify_ast(c0_ast)
        c1_s = simplify_ast(c1_ast)
        c1_str = ast.unparse(c1_s)
        try:
            c1_val = eval_expr(c1_str, builder.env)
        except (ValueError, ZeroDivisionError, OverflowError):
            c1_val = 0.0
        if abs(c1_val) >= 1e-12:
            f0 = ast.unparse(c0_s)
            return simplify_expr(f'(({target_name})-({f0}))/({c1_str})')
    f0 = simplify_expr(without_control(expr, control))
    f1 = simplify_expr(substitute_control(expr, control, '1'))
    others = [name for name in dict.fromkeys(IDENTIFIER.findall(expr))
              if name != control and name in builder.env]
    dynamic_slope = False
    for other in others:
        probe = {**builder.env, other: builder.env[other] + .25}
        try:
            shifted = eval_expr(f1, probe) - eval_expr(f0, probe)
        except (ValueError, ZeroDivisionError):
            dynamic_slope = True
            break
        if abs(shifted - weight) > 1e-6:
            dynamic_slope = True
            break
    if dynamic_slope:
        slope = simplify_expr(f'({f1})-({f0})')
        return simplify_expr(f'(({target_name})-({f0}))/({slope})')
    return simplify_expr(f'(({target_name})-({f0}))/{weight:.12g}')


def expand_driven_controls(expr, builder, controls):
    rows={row['name']:row['expr'] for row in builder.vars_list if row['name'] in controls and row.get('expr')}
    cache={}
    def expand(text, trail=frozenset()):
        def repl(match):
            name=match[0]
            if name in rows and name not in trail:
                if name not in cache:
                    cache[name]=simplify_expr(expand(rows[name], trail|{name}))
                return f"({cache[name]})"
            return name
        return IDENTIFIER.sub(repl,text)
    return simplify_expr(expand(expr))


def ordered_variables(variables):
    lookup={row['name']:row for row in variables}
    ordered=[]
    visited=set()
    pending=set()

    def visit(name):
        if name in visited:
            return
        if name in pending:
            raise ValueError('尺寸驱动和现有站位形成循环。')
        pending.add(name)
        row=lookup[name]
        for dependency in IDENTIFIER.findall(row.get('expr','')):
            if dependency in lookup:
                visit(dependency)
        pending.remove(name)
        visited.add(name)
        ordered.append(row)

    for name in lookup:
        visit(name)
    return ordered


def refresh_variables(builder):
    builder.vars_list=ordered_variables(builder.vars_list)
    for row in builder.vars_list:
        if 'expr' in row:
            row['value']=eval_expr(row['expr'],builder.env)
            builder.env[row['name']]=row['value']


def new_control(builder, name, label, mutations, step=.08):
    if label.deviation:
        hi,lo=label.deviation
        builder.add_tol_var(name,'deviation',nominal=label.value,es=hi,ei=lo)
        record=builder.tol_vars[name]
        mutations[record['nom_var']]=round(label.value+step,8)
        return {'deviations':[record['nom_var'],record['es_var'],record['ei_var']]}
    if label.limits:
        upper,lower=label.limits
        builder.add_tol_var(name,'limits',min_val=lower,max_val=upper)
        record=builder.tol_vars[name]
        mutations[record['max_var']]=round(upper+step,8)
        mutations[record['min_var']]=round(lower+step,8)
        return {'limits':[record['max_var'],record['min_var']]}
    builder.add_var(name,label.value)
    mutations[name]=round(label.value+step,8)
    return {}


def register_driven_size(builder, name, label, mutations, assignments, step):
    """Replace solved station degrees of freedom while retaining their dependants."""
    rows={row['name']:row for row in builder.vars_list}
    previous={key:rows[key].copy() for key in assignments}
    count=len(builder.vars_list)
    tolerance=new_control(builder,name,label,mutations,step)
    additions=builder.vars_list[count:]
    for key,expr in assignments.items():
        rows[key]['expr']=expr
    try:
        refresh_variables(builder)
    except ValueError:
        for row in additions:
            key=row['name']
            builder.env.pop(key,None)
            mutations.pop(key,None)
        del builder.vars_list[count:]
        builder.tol_vars.pop(name,None)
        builder.metadata['tolerances']=[r for r in builder.metadata['tolerances'] if r['name']!=name]
        builder._has_tol_state='Tol_State' in builder.env
        for key,old in previous.items():
            rows[key].clear()
            rows[key].update(old)
        refresh_variables(builder)
        return None
    for key in assignments:
        mutations.pop(key,None)
    return tolerance


def move_bore_walls(builder, name, bores, baseline):
    """Drive opposite bore walls symmetrically in each matched section."""
    report=[]
    bindings=defaultdict(list)
    for row in builder.bind_vertices:
        if not row.get('dimensionGuide'):
            bindings[row['handle']].append(row)
    for bore in bores:
        axis=bore['axis']
        across='xy'[axis]
        along='xy'[1-axis]
        start,end=bore['span']
        lo,hi=bore['walls']
        center=(lo+hi)/2
        found=[]
        for polarity,height in ((-1,lo),(1,hi)):
            selected=[]
            wall=[]
            for handle,rows in bindings.items():
                on_wall=[]
                for row in rows:
                    y=row['a'+across]+row['v'+across]
                    x=row['a'+along]+row['v'+along]
                    if abs(y-height)<.016 and start-.04<=x<=end+.04:
                        selected.append(row)
                        on_wall.append((x,row['edge']+row['endpoint']))
                if len(on_wall)>=2:
                    points=sorted(on_wall)
                    if points[-1][0]-points[0][0]>=.80*(end-start):
                        wall.append((handle,points[0][1],points[-1][1]))
            if len(wall)!=1:
                return []
            found.append((polarity,selected,wall[0]))
        report.append((bore,center,found))
    result=[]
    for bore,center,found in report:
        axis=bore['axis']
        across='xy'[axis]
        for polarity,selected,_ in found:
            for row in selected:
                offset=center-row['a'+across]
                coefficient=polarity*.5*bore['scale']
                row['f'+across]=f'({offset:.12g})+({coefficient:.12g})*{name}'
                row['v'+across]=offset+coefficient*baseline
        result.append(dict(page=bore['page'], axis=axis, centerMm=center, scale=bore['scale'],
                           lower=found[0][2], upper=found[1][2]))
    return result


def retire_replaced_angle_trials(builder,coverage,mutations,design_names):
    """Keep angle checks whose inferred relationship survived the source sizes."""
    if not design_names:
        return []
    trial={**builder.env,**mutations}
    depends={}
    for row in builder.vars_list:
        name=row['name']
        if 'expr' in row:
            trial[name]=eval_expr(row['expr'],trial)
        depends[name]={name} | {c for ref in IDENTIFIER.findall(row.get('expr','')) for c in depends.get(ref,())}
    vertices={(row['handle'],row['edge']+row['endpoint']):row for row in builder.bind_vertices
              if not row.get('dimensionGuide')}

    def projected(row,values):
        return Vec2(*(row['a'+axis]+(eval_expr(row['f'+axis],values) if row['f'+axis] else row['v'+axis])
                      for axis in 'xy'))

    retired=[]
    for feature in coverage['discovered']:
        if 'axis' not in feature or not feature.get('angles'):
            continue
        along=Vec2(feature['axis'])
        across=along.orthogonal()
        for name,refs in list(feature.get('angles',{}).items()):
            endpoints=[vertices[tuple(reference)] for reference in refs]
            related={p for row in endpoints for axis in 'xy' for token in IDENTIFIER.findall(str(row['f'+axis] or ''))
                     for p in depends.get(token,())}
            if not related.intersection(design_names):
                continue
            errors=[]
            for state in (builder.env,trial):
                a,b=(projected(row,state) for row in endpoints)
                difference=b-a
                angle=math.degrees(math.atan2(difference.dot(across),difference.dot(along)))
                errors.append(abs(math.remainder(angle-state[name],180)))
            if max(errors)>.065:
                del feature['angles'][name]
                feature['parameters'][name]='轮廓辅助角'
                mutations.pop(name,None)
                retired.append(name)
    return retired
