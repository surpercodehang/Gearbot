"""Change one tolerance input in a fresh DWG and inspect the saved drawing."""
import re
import subprocess
from collections import defaultdict
from pathlib import Path
from tempfile import TemporaryDirectory
import threading

import ezdxf

from engine.param_builder import cold_reload_mutate, eval_expr, read_dxf_fast
from geometry_roles import DESIGN_TARGETS, classify_entity
from source_callouts import read_source_callouts


NUMBER = r'[+-]?\d+(?:\.\d+)?'
STACK = re.compile(fr'({NUMBER})\s*\^\s*({NUMBER})')
PLUS_MINUS = re.compile(fr'({NUMBER})\s*±\s*({NUMBER})')


def parameter_values(variables, edits):
    values = {}
    for row in variables:
        name = row['name']
        values[name] = eval_expr(row['expr'], values) if row.get('expr') else edits.get(name, row['value'])
    return values


def absolute_bounds(binding, values):
    if binding['tol_mode'] == 'limits':
        return values[binding['max_var']], values[binding['min_var']]
    nominal = values[binding['nom_var']]
    return nominal + values[binding['es_var']], nominal + values[binding['ei_var']]


def inspect_readout(doc, item, values):
    dim = doc.entitydb[item['handle']]
    if dim.dxftype() != 'DIMENSION' or not dim.has_extension_dict or 'ACAD_DIMASSOC' not in dim.get_extension_dict():
        raise ValueError(f"尺寸 {item['handle']} 缺少原生关联。")
    upper, lower = absolute_bounds(item, values)
    if 'callout' in item:
        row = item['callout']
        reading = read_source_callouts(doc, [row], values)[row['handle']]
        return dict(handle=row['handle'], component=row['parameter'], measured=reading['value'],
                    text=reading['text'], upper=upper, lower=lower)
    block = dim.get_geometry_block()
    text = ' '.join(e.plain_text() for e in block or () if e.dxftype() in ('TEXT', 'MTEXT'))
    plain = re.sub(r'\\U\+00B0|%%d|°', '', text, flags=re.I).replace(',','.')
    plain = re.sub(r'\\U\+00B1|%%p','±',plain,flags=re.I)
    stack = STACK.search(plain)
    solved = values[item['value_var']]
    measured = dim.get_measurement()
    if dim.dimtype in (2, 5):
        measured = min(measured % 360, -measured % 360)
    else:
        measured *= abs(dim.override().get('dimlfac', 1))

    style = item.get('nominal_deviation')
    if style is None and item.get('tol_display', 'limits') == 'limits':
        observed = list(map(float, stack.groups())) if stack else []
        expected = [upper, lower]
    else:
        base = values[item['nom_var']] if style is not None else solved
        expected = [base, upper-base, lower-base]
        symmetric = PLUS_MINUS.search(plain)
        stem = re.findall(NUMBER, plain[:stack.start()]) if stack else []
        if symmetric:
            nominal, margin = map(float, symmetric.groups())
            observed = [nominal, margin, -margin]
        else:
            observed = list(map(float, [stem[-1], *stack.groups()])) if stem else []
    precision = [1e-7]*len(expected)
    if style is None and item.get('tol_display') == 'deviation':
        # This native style displays the measured stem at the authored DIMDEC.
        # The tolerance components themselves still have to match both bounds.
        precision[0] += .5*10**-dim.override().get('dimdec',2)
    if len(observed) != len(expected) or any(abs(a-b)>p for a,b,p in zip(observed, expected, precision)):
        raise ValueError(f"尺寸 {item['handle']} 预期显示 {expected}，DWG 读数为 {text!r}。")
    if abs(measured-solved)>.002:
        raise ValueError(f"尺寸 {item['handle']} 的工程量应为 {solved:g}，DWG 实测 {measured:g}。")
    return dict(handle=item['handle'], text=text, measured=round(measured, 8), upper=upper, lower=lower)


def geometry_motion(before, after, bindings, nominal, trial):
    """Compare bound coordinate deltas, keeping process and part evidence separate."""
    moved = defaultdict(set)
    deltas = {None: 0., '': 0.}
    def compare(handle, expr, actual_delta):
        if expr not in deltas:
            deltas[expr] = eval_expr(expr, trial)-eval_expr(expr, nominal)
        expected = deltas[expr]
        # A smaller view may move less than the general sheet-space residual
        # tolerance. Test its own expected travel even if the main view moves.
        tolerance = min(.005, max(.000005, abs(expected)*.05))
        if abs(actual_delta-expected)>tolerance:
            raise ValueError(f'图元 {handle} 预计移动 {expected:.6g} mm，复载实测 {actual_delta:.6g} mm。')
        if abs(expected)>1e-7 and actual_delta*expected>0 and abs(actual_delta-expected)<=max(abs(expected)*.05,1e-7):
            role = bindings.get('target_roles', {}).get(handle)
            if role is None:
                role = classify_entity(before.entitydb[handle], bindings['metadata'])
            moved[role].add(handle)

    for row in bindings.get('bind_circles', ()):
        h = row['handle']
        a, b = before.entitydb[h].dxf, after.entitydb[h].dxf
        for axis in ('x','y'):
            compare(h, row.get('c'+axis+'_expr'), getattr(b.center,axis)-getattr(a.center,axis))
        compare(h, row['dia_expr'], 2*(b.radius-a.radius))
    for row in bindings.get('bind_vertices', ()):
        h = row['handle']
        i = row['edge']+row['endpoint']
        pair = [doc.entitydb[h] for doc in (before,after)]
        a,b = [e[i] if e.dxftype()=='LWPOLYLINE' else (e.dxf.end if i else e.dxf.start) for e in pair]
        for j,axis in enumerate('xy'):
            compare(h, row.get('f'+axis), b[j]-a[j])
    for handle in bindings.get('fixed_outline_handles', ()):
        a,b=(doc.entitydb[handle] for doc in (before,after))
        if (a.dxftype()!=b.dxftype() or (a.dxftype()=='LWPOLYLINE' and
                (len(a)!=len(b) or a.closed!=b.closed))):
            raise ValueError(f'固定轮廓 {handle} 的图元类型或顶点拓扑发生变化。')
        for first,last in zip(fixed_coordinates(a),fixed_coordinates(b),strict=True):
            compare(handle,None,last-first)
    return {role:len(handles) for role,handles in moved.items()}


def fixed_coordinates(entity):
    if entity.dxftype()=='CIRCLE':
        return (*entity.dxf.center.xy, 2*entity.dxf.radius)
    if entity.dxftype()=='LINE':
        return (*entity.dxf.start.xy, *entity.dxf.end.xy)
    if entity.dxftype()=='LWPOLYLINE':
        return (value for point in entity.get_points('xy') for value in point)
    raise ValueError(f'无法复测固定轮廓 {entity.dxf.handle} 的 {entity.dxftype()} 几何。')


_DXF_READ_LOCK = threading.Lock()


def verify_tolerance_edits(dwg, dxf, bindings, coverage, workdir, before_doc=None, executor=None, read_lock=None):
    metadata = bindings['metadata']
    by_name = defaultdict(list)
    for item in metadata.get('dim_tol_bindings', ()):
        by_name[item['value_var']].append(item)
    source = defaultdict(list)
    for row in coverage.get('sourceCallouts', ()):
        source[row['parameter']].append(row)
    for record in metadata.get('tolerances', ()):
        fields = ('max_var','min_var') if record['tol_mode']=='limits' else ('nom_var','es_var','ei_var')
        if all(source.get(record[key]) for key in fields):
            for key in fields:
                by_name[record['value_var']].extend(dict(record,handle=row['handle'],callout=row)
                                                    for row in source[record[key]])
    modes = {}
    for name,items in sorted(by_name.items(), key=lambda entry:-len(entry[1])):
        modes.setdefault(items[0]['tol_mode'], name)
    report = dict(status='notApplicable', representatives=modes, trials=[], issues=[],
                  boundDimensions=sum(map(len, by_name.values())),
                  withoutBoundDisplay=[r['name'] for r in metadata.get('tolerances', ())
                                       if r['value_var'] not in by_name])
    marked = set(coverage.get('recipeMarks', ())) | set(source)
    for name in report['withoutBoundDisplay']:
        if name in marked:
            report['issues'].append(dict(phase='nominal', parameter=name,
                                         reason='图面公差已有设计量，上下限或偏差读数仍待绑定。'))
    if not modes:
        if report['issues']:
            report['status'] = 'partial'
        return report
    variables = [*bindings['vars'], *bindings.get('audit_vars',())]
    baseline = parameter_values(variables, {})
    plans = []
    for mode,name in modes.items():
        item = by_name[name][0]
        upper, lower = absolute_bounds(item, baseline)
        # Widen the original interval by a fraction of its width. The extra
        # digit exercises live precision without a large contour change.
        delta = round((upper-lower)*.1, 8)
        if delta <= 0:
            delta = .001
        for side,key,sign in [('upper','max_var' if mode=='limits' else 'es_var',1),
                              ('lower','min_var' if mode=='limits' else 'ei_var',-1)]:
            control = item[key]
            plans.append((side, {control:round(baseline[control]+sign*delta, 8)}, [name]))
    if 'Tol_State' in baseline:
        plans.extend((phase, {'Tol_State':value}, list(by_name)) for phase,value in [('minimum',0), ('maximum',1)])

    dxf_lock = read_lock or _DXF_READ_LOCK
    with TemporaryDirectory(dir=workdir) as tmp:
        tmp_dir = Path(tmp)
        def _run_plan_cad(idx, edits):
            out_base = tmp_dir / f'trial_{idx}'
            cold_reload_mutate(dwg, edits, out_base.with_suffix('.dwg'), out_base.with_suffix('.dxf'),
                               run_paramsync=False, load_live_sync=True)
            return read_dxf_fast(out_base.with_suffix('.dxf'), lock=dxf_lock)

        pool = executor
        prepared = []
        for idx, (phase, edits, names) in enumerate(plans):
            trial = parameter_values(variables, edits)
            reused = all(trial[k] == baseline[k] for k in edits)
            fut = None
            if not reused and pool is not None:
                fut = pool.submit(_run_plan_cad, idx, edits)
            prepared.append((idx, phase, edits, names, trial, reused, fut))

        if before_doc is not None:
            before = before_doc
        else:
            before = read_dxf_fast(dxf, lock=dxf_lock)

        for idx, phase, edits, names, trial, reused, fut in prepared:
            case = dict(phase=phase, edits=edits, readouts=[], issues=[])
            report['trials'].append(case)
            try:
                case['baselineReused'] = reused
                if reused:
                    doc = before
                elif fut is not None:
                    doc = fut.result()
                else:
                    doc = _run_plan_cad(idx, edits)
                checked = set()
                checked_source = set()
                for name,items in by_name.items():
                    for item in items:
                        checked.add(item['handle'])
                        if 'callout' in item:
                            checked_source.add(item['handle'])
                        try:
                            if phase in ('minimum','maximum'):
                                upper, lower = absolute_bounds(item,trial)
                                bound = lower if phase=='minimum' else upper
                                if abs(trial[name]-bound)>1e-7:
                                    raise ValueError(f'公差状态 {phase} 时 {name} 未到达边界 {bound:g}。')
                            reading = inspect_readout(doc, item, trial)
                            if name in names:
                                case['readouts'].append(dict(parameter=name, **reading))
                        except (KeyError, ValueError) as error:
                            case['issues'].append(f"{name} [{item['handle']}]：{error}")
                # A local edit can change a derived readout or disturb another
                # dimension. Check the saved text and association of both.
                for row in coverage.get('sourceCallouts', ()):
                    if row['handle'] in checked_source:
                        continue
                    checked.add(row['handle'])
                    try:
                        read_source_callouts(doc,[row],trial)
                    except (KeyError, ValueError) as error:
                        case['issues'].append(f"{row['parameter']} [{row['handle']}]：{error}")
                case['checkedReadouts'] = len(checked)
                case['movedByRole'] = geometry_motion(before, doc, bindings, baseline, trial)
                if phase in ('upper','lower') and abs(trial[names[0]]-baseline[names[0]])>1e-7:
                    if not any(case['movedByRole'].get(role) for role in DESIGN_TARGETS):
                        case['issues'].append(f"参数 {names[0]} 缺少零件轮廓或工艺几何的移动证据。")
            except (ValueError, KeyError, OSError, ArithmeticError, RuntimeError, subprocess.TimeoutExpired,
                    ezdxf.DXFError) as error:
                case['issues'].append(str(error))
            report['issues'].extend(dict(phase=phase, edits=edits, reason=issue) for issue in case['issues'])
    report['status'] = 'partial' if report['issues'] else 'passed'
    return report
