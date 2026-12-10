"""Drive verified source sizes through the constraints of the measured part."""
from collections import defaultdict
import math
import re

from ezdxf.math import Vec2

from engine.param_builder import eval_expr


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


def expand_driven_controls(expr, builder, controls):
    rows={row['name']:row['expr'] for row in builder.vars_list if row['name'] in controls}
    def expand(text):
        return IDENTIFIER.sub(lambda match:f"({expand(rows[match[0]])})" if match[0] in rows else match[0],text)
    return expand(expr)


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
