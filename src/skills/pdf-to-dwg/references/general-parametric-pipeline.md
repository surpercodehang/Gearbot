# GearBot 通用 PDF → 参数化 DWG 引擎架构（无单图硬编码）

GearBot 的二维参数化能力按 **6 阶段纯通用流水线**运行，对任何新上传的矢量工程图 PDF（无论来自 AutoCAD、UG/NX、SolidWorks、Creo，还是 1:1 原比例 / 600-DPI 缩印打印件 / 矢量转曲字体 / 多视图多比例图纸）自动生效，不依赖任何图纸文件名、SHA-256 指纹或手工坐标配方。

## 六阶段通用能力一览

| 阶段 | 核心模块 | 解决的通用工程图难题 |
| --- | --- | --- |
| 1. 矢量字形与标注见证识别 | `stroke_readouts.py`、`automatic_dimensions.py`、`angular_dimensions.py`、`radius_dimensions.py` | 全转曲单笔画数字/公差识别（Chamfer + p96 Hausdorff 防 `9↔8`/`6↔8` 误读）、分段 `ARC/SPLINE` 组合 `Ø` 符号提取、扫描线填充箭头滤除、相邻检验框（`<SC>`/`[DSC]`）切分、`DIMBREAK` 断口界线续接、分裂共线引线拼接、600-DPI 缩印网格跨度加权比例聚类与局部放大倍数推导。 |
| 2. 多视图几何与端面圆恢复 | `drawing_topology.py`、`inferred_features.py`、`section_bores.py` | Kasa 最小二乘圆拟合（恢复 4 段象限 `ARC` 拼接的同心端面圆）、高密图纸线性/角度/半径联合见证门控、缩印主视图大剖面恢复、有标注图纸仅对真实标注斜边建立 `tan(Angle)` 站位（防止未标注小倒角把横向拉长泄漏成纵向畸变）。 |
| 3. 原生 AutoCAD 参数约束 | `features.py`、`dimension_controls.py`、`angular_profiles.py`、`engine/ParametricEngine.cs` | 生成 `AssocVariable` + `Assoc2dConstraintGroup` + `DIMASSOC` 原生可整条选择的尺寸对象；支持对称直径/通孔求解、`Tol_State` 极限切换及单侧公差编辑、两线/三点原生角度标注、切线保形半径标注。 |
| 4. 跨视图耦合与同视图联动 | `cross_view_graph.py`、`propagation.py`、`source_callouts.py` | **跨视图**：主视图↔侧/端视图双向直径联动、侧视图极角/孔阵列→主视图投影孔槽、侧视图斜面角→主视图高平齐投影、局部放大视图↔主视图共用参数。<br>**同视图**：轴向尺寸链顺推、径向倒角/台阶跟随、内部孔特征平移、中心线自动伸缩、剖切符号与原生实心填充箭头同步移动、1 对 1 注释文字绑定与外置延伸尺寸随动。 |
| 5. 原生关联剖面线升级 | `hatch_upgrade.py`、`engine/ParametricEngine.cs` | 自动识别封闭剖面区域内的等距平行剖面线群，替换升级为绑定动态外边界及岛孔的原生关联 `HATCH`，拉长或变径后剖面线自动无缺口重填。 |
| 6. AutoCAD 直改同步与复载闭环 | `engine/LiveReadouts.cs`、`engine/DimensionLayout.cs`、`tolerance_trials.py` | 桌面端 `GearBotDimensionLive.dll` 监听 AutoCAD 参数管理器直接改值事件，实时刷新关联文字/引线/填充/公差显示并延迟执行零重叠避让；转换时自动完成冷重开 `nativeEditChecks`、`toleranceTrials`、`hatchChecks` 与 `readoutLayout` 复核。 |

## 运行与验收入口

- **新图默认即走通用流程**：上传任意新 PDF 后点击「生成二维参数化 DWG」（`mode="both"`）即自动启用全部 6 个通用阶段；对于存在历史演示指纹的旧图，选择「按新图通用流程参数化」（`genericOnly=true`）强制跳过历史配方。
- **交付核对文件**：
  - `*-参数化.dwg`：可直接在 AutoCAD 参数管理器（`PARAMETERS`）改值驱动几何与标注。
  - `参数索引.csv`：列出所有可编辑设计量、当前名义值、单位、视图与受控几何对象数。
  - `联动关系.csv`：完整记录每一条跨视图与同视图尺寸链/附着联动公式，可在工作台点击「查看联动」浏览。
  - `转换记录.json`：`parametric.coverageStats.generalPipeline` 记录本次启用的通用阶段与实测指标（`verifiedCallouts`、`nativeDirectEditChanged`、`crossViewDiameters`、`totalLinkageEdges`、`associativeHatches`、`toleranceStatus`、`remainingOverlaps`）。
- **自动化回归保护**：
  - `tests/unseen-cross-view-propagation.py`：合成跨视图极角、斜面高平齐投影、轴向尺寸链、局部放大与双向直径验证。
  - `tests/unseen-printed-to-fit-nx.py`：合成 600-DPI 缩印全转曲矢量字、组合 `Ø`、堆叠上下限、`DIMBREAK`、分裂引线、4 弧端面圆跨视图耦合、关联 `ANSI31` 剖面线与零跨轴漂移往返验证。
