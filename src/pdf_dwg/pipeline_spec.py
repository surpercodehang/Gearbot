"""Declarative specification and capability summary for GearBot's unified
general-purpose PDF-to-Parametric-DWG pipeline.

All stages operate purely on geometric, topological, and drafting-standard
evidence with zero per-drawing hardcoding or SHA-256 branching.
"""

PIPELINE_VERSION = "2.0-general"

PIPELINE_STAGES = (
    dict(
        id="vector_glyph_and_witness",
        name="矢量字形与标注见证识别",
        modules=("stroke_readouts.py", "automatic_dimensions.py", "angular_dimensions.py", "radius_dimensions.py"),
        capabilities=(
            "Chamfer + p96 Hausdorff 矢量笔画数字/公差/符号识别",
            "原生 CIRCLE 与分段 ARC/SPLINE 组合 Ø 符号提取",
            "堆叠上下限、对称/非对称偏差、MAX/MIN、内联角度圆环与半径 R 解析",
            "DIMBREAK 断口尺寸界线续接与共线分裂引线拼接",
            "600-DPI 缩印网格跨度加权比例聚类与多比例局部放大推导",
        ),
    ),
    dict(
        id="topology_and_view_recovery",
        name="多视图轮廓与端面圆恢复",
        modules=("drawing_topology.py", "inferred_features.py", "section_bores.py"),
        capabilities=(
            "Kasa 最小二乘圆拟合（支持 4 段弧拼圆与缩印量化容差）",
            "高密图纸线性/角度/半径联合见证门控与缩印大剖面恢复",
            "有标注图纸仅对真实标注斜边建立角度站位，避免未标注倒角跨轴畸变",
        ),
    ),
    dict(
        id="native_associative_binding",
        name="原生 AutoCAD 参数约束与公差控制",
        modules=("features.py", "dimension_controls.py", "angular_profiles.py", "engine/ParametricEngine.cs"),
        capabilities=(
            "AssocVariable + Assoc2dConstraintGroup + DIMASSOC 原生整条可编辑尺寸",
            "对称直径/通孔求解、Tol_State 极限切换及单侧公差独立试改",
            "切线保形原生半径标注与两线/三点原生角度标注",
        ),
    ),
    dict(
        id="cross_view_and_chain_propagation",
        name="跨视图正交耦合与同视图牵一发动全身传播",
        modules=("cross_view_graph.py", "propagation.py", "source_callouts.py"),
        capabilities=(
            "主视图↔侧/端视图双向直径耦合（含箭尖见证跨度精确对齐）",
            "侧视图极角/孔阵列→主视图投影孔槽、侧视图斜面角→主视图高平齐投影",
            "局部放大视图↔主视图共用参数映射",
            "轴向尺寸链顺推、径向倒角/台阶跟随、内部孔特征平移",
            "中心线、剖切符号+实心填充箭头、1对1标注文字与外置关联尺寸同步随动",
        ),
    ),
    dict(
        id="associative_section_hatching",
        name="原生关联剖面线升级",
        modules=("hatch_upgrade.py", "engine/ParametricEngine.cs"),
        capabilities=(
            "将静态平行剖面线群自动升级为绑定动态边界与岛孔的原生关联 HATCH",
            "拉伸/变径后剖面线自动重算填充，无空白缺口",
        ),
    ),
    dict(
        id="live_sync_and_verification",
        name="AutoCAD 直改实时同步与独立复载闭环验证",
        modules=("engine/LiveReadouts.cs", "engine/DimensionLayout.cs", "tolerance_trials.py", "convert.py"),
        capabilities=(
            "GearBotDimensionLive.dll 响应参数管理器直接改值实时刷新文字/引线/填充/避让",
            "冷重开 nativeEditChecks、toleranceTrials、hatchChecks 与零重叠 readoutLayout 复核",
        ),
    ),
)


def summarize_pipeline_capabilities(coverage, stats, *, automatic=False, generic_only=False, basic_fallback=False):
    """Build a compact runtime capability summary embedded in 转换记录.json."""
    rec = coverage.get("dimensionRecognition") or stats.get("dimensionRecognition") or {}
    link = (coverage.get("linkageGraph") or {}).get("summary") or rec.get("linkageSummary") or {}
    hatch_checks = stats.get("hatchChecks") or {}
    native_edit = stats.get("nativeEditChecks") or {}
    layout = stats.get("readoutLayout") or {}
    tol = stats.get("toleranceTrials") or {}
    mode = (
        "basic-fallback" if basic_fallback
        else "general-automatic" if automatic
        else "recipe"
    )
    active = []
    if automatic:
        active.append("vector_glyph_and_witness")
        active.append("topology_and_view_recovery")
    if stats.get("verifiedSourceCallouts") or coverage.get("sourceCallouts"):
        active.append("native_associative_binding")
    if link.get("totalLinks", 0) > 0:
        active.append("cross_view_and_chain_propagation")
    if rec.get("upgradedAssocHatches", 0) > 0 or (hatch_checks.get("nominal") or {}).get("hatches", 0) > 0:
        active.append("associative_section_hatching")
    if native_edit or layout:
        active.append("live_sync_and_verification")
    return dict(
        version=PIPELINE_VERSION,
        mode=mode,
        genericOnly=bool(generic_only),
        zeroDrawingHardcoding=bool(automatic),
        activeStages=active,
        metrics=dict(
            verifiedCallouts=int(stats.get("verifiedSourceCallouts", 0) or 0),
            changedCallouts=int(stats.get("changedSourceCallouts", 0) or 0),
            nativeDirectEditChanged=int(native_edit.get("changedReadouts", 0) or 0),
            crossViewDiameters=int(link.get("crossViewDiameters", 0) or 0),
            totalLinkageEdges=int(link.get("totalLinks", 0) or 0),
            linkedViews=int(link.get("views", 0) or 0),
            associativeHatches=int((hatch_checks.get("nativeEdit") or hatch_checks.get("nominal") or {}).get("hatches", 0) or 0),
            toleranceStatus=tol.get("status") if isinstance(tol, dict) else None,
            remainingOverlaps=int(
                ((layout.get("nominal") or {}).get("remainingOverlaps", 0) or 0)
                + ((layout.get("trial") or {}).get("remainingOverlaps", 0) or 0)
            ),
        ),
    )
