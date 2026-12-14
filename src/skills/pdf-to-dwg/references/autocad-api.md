# GearBot 的 AutoCAD 接口知识

## 工具与输入

| 工作 | GearBot 接口 | 关键输入和结果 |
| --- | --- | --- |
| 核对图面 | `read_project_file` | 用项目相对路径、从 1 起的页码、`image=true` 和可选 `crop` 读取原图的尺寸、基准、剖切位置和单位。 |
| 检查导入几何 | `inspect_cad_pdf` | 输入 `path`，可选 `page`、页内纸面毫米 `region`、`offset`。返回 SHA-256、图层线宽、页偏移和候选轮廓。 |
| 学习配方 | `read_cad_recipe_guide` | `topic=general` 返回 6 阶段纯通用参数化流水线能力。`topic=recipe` 返回本机配方字段和坐标。`topic=api` 读取接口。`topic=handover` 读取案例复核方法，可传 `example` 分页查看所选案例的参考配方。 |
| 写入本图关系 | `write_project_file` | 输入 JSON 文件名和完整内容，使用工具返回的 `工作文件/…json` 路径。配方用 `source_sha256` 绑定原图。 |
| 运行转换 | `convert_pdf_to_dwg` | `path` 指当前项目资料。用 `mode=both` 交付二维参数图，用 `mode=solid` 另存三维实体。需要定制时传 `recipe`。要求跳过专用配方时用 `mode=both, genericOnly=true`，省略 `recipe`。结果中的 `genericOnly` 记录实际使用的模式。`dimensionReview` 指向逐页尺寸清单，`dimensionReviewStats` 汇总已验证、参考和待核对项。 |

## 二维约束的写入和复载

同形跨页剖面可用 `source_view` 提取并在独立的 `view` 中重建。用同一设计量改参后，按各页比例分别量轮廓。线性、角度、半径和直径支持 `basic: true` 的方框读数。原生半径和直径用 `DIMASSOC` 绑定 `circle_id`，重开后校核标注与实际圆尺寸。用于测量的隐藏圆排除在参数所驱动的实际零件对象数之外。

原位整条线性标注用 `source_callouts[].dimension`。尺寸线、界线、箭头和读数均归同一 `DIMENSION` 对象，关联测量端点存入 `DIMASSOC`。复载检查内部尺寸几何、上下限读数和旧笔画关闭层。测量引导线排除在设计参数驱动的零件对象数之外。

设计量使用有名的 `AssocVariable`。顶点坐标、固定位置或直径表达式可由 `AssocValueDependency` 按对象 ID 引用匿名变量。约束关联保存在 DWG 中。复载时执行 `-PARAMETERS` 的 `?` 并核对参数索引，`visibleNativeParameters` 记录可见名称总数。这个数字包括可编辑设计量和具名推导量，几何覆盖另外以 `linkedDesign` 和 `markedDesign` 核对。[Autodesk 的关联变量接口](https://help.autodesk.com/cloudhelp/2026/ENU/OARX-ManagedRefGuide/files/OARX-ManagedRefGuide-Autodesk_AutoCAD_DatabaseServices_AssocVariable.html)

新图的默认调用为 `convert_pdf_to_dwg({path, mode:"both"})`。转换记录的 `coverage.discovered` 保存每个自动识别特征的坐标轴、比例来源和 AutoCAD 对象句柄。`coverageStats.inferredFeatures` 按特征类型汇总。孔阵列的孔心共同引用节圆直径；斜面可用独立角度及纵向距离推导横向站位。复载后按局部轴向重测宽度、节圆、直径和带端点依据的面角，分别记录 `maxFeatureErrorMm` 与 `maxFaceAngleErrorDeg`。若高级约束复核失败，工具从原始导入重试基础轮廓，覆盖变化及原因返回在 `coverageWarning`。

本机 `accoreconsole.exe` 调用 `-PDFIMPORT`，将各页放到已知纸面偏移。`PDFIMPORTMODE`、`PDFIMPORTLAYERS` 和 `PDFIMPORTFILTER` 控制导入行为。比例尺标在局部视图时，先将纸上距离除以该视图的比例系数。PDF 的可见尺寸有时已经转为字形或线条，需用其标注值和几何位置确定设计意图。[Autodesk 的 PDF 导入说明](https://help.autodesk.com/cloudhelp/2026/ENU/AutoCAD-Core/files/GUID-D18A3DE4-6BAC-432C-BA4F-6A581EFE3E4E.htm)

引擎在本机加载与已安装 AutoCAD 托管程序集匹配的组件。以下方法供理解和排查约束使用。GearBot 对话中通过声明式配方调用。

| 目标 | 引擎调用 | 配方含义 |
| --- | --- | --- |
| 建立设计变量 | `AssocNetwork.AddAction`、`AssocVariable.SetName`、`SetExpression`、`AssocValueDependency.AttachToObject` | `params` 定义独立量或依赖公式。例：孔径 `BoreDia` 直接可改，孔壁位置按 `BoreDia/2` 计算。 |
| 定位顶点或孔心 | `Assoc2dConstraintGroup.AddConstrainedGeometry`、`GetConstrainedGeometry`、`AddDistanceConstraint` | 选取边的端点或圆心。把到固定基准的 X、Y 距离分别绑定到各自表达式，多视图共用零件参数。 |
| 约束孔径 | `Assoc2dConstraintGroup.AddRadiusDiameterConstraint`，类型为 `CircleDiameter` | `circles[].diameter` 为直径。装饰范围圆可设 `bind: false`。 |
| 标注与公差 | `Dimension.RecomputeDimensionBlock`、`Dimension.TextPosition`、`AssocManager.EvaluateTopLevelNetwork` | `tol_mode` 配合 `Tol_State` 控制极限或偏差。原生标注取值、文本位置和长度公差由配方的 `dims` 控制。 |
| 证明参数可编辑 | 引擎命令 `PARAMBUILD` 写入约束，再由另一个进程打开 DWG、执行 AutoCAD `-PARAMETERS` 的 `Edit`，或通过 `GBEDITPARAMS` 在事务中批量调用 `AssocVariable.SetExpression`，再用 `PARAMSYNC` 求解 | 根据副本中实测顶点、圆心和直径核对公式。生产文件保留名义状态。在 AutoCAD 参数管理器 `PARAMETERS` 中按 `parameterTable.editable` 选择设计量。 |

大量特征按实体分配到多个原生二维约束组，共用的命名设计量仍可在多个组中引用。批量改参校验写入数量，然后在独立复载的 DXF 中逐点核对坐标、圆心、直径和轮廓尺寸，允许最大残差为 0.005 图纸毫米。完整参数索引随 DWG 交付。

参数变量与几何约束均由 AutoCAD 存储在二维 DWG 中。纸面注释可以保留为原始 CAD 对象；报告中的覆盖范围才表示确实绑定的部分。[设计变量](https://help.autodesk.com/cloudhelp/2026/ENU/OARX-ManagedRefGuide/files/OARX-ManagedRefGuide-Autodesk_AutoCAD_DatabaseServices_AssocVariable.html) · [二维约束组](https://help.autodesk.com/cloudhelp/2026/ENU/OARX-ManagedRefGuide/files/OARX-ManagedRefGuide-Autodesk_AutoCAD_DatabaseServices_Assoc2dConstraintGroup.html)

## 既有 DWG 的参数审计

在副本中用 `-PARAMETERS` 的 `?` 读取可见名称、表达式和当前值，再沿 `AssocVariable`、`AssocValueDependency` 和二维约束组定位受控几何。从 `DIMASSOC` 查标注实际引用的对象。引用为 `Defpoints` 引导线时，继续核对共用表达式所驱动的实际轮廓，并在直接改参和复载后测量该轮廓。图纸的视图、参数和实体设置记录可作为定位线索，实体状态以 DWG 中的实际图元为准。 [Autodesk 关联约束组](https://help.autodesk.com/cloudhelp/2026/ENU/OARX-ManagedRefGuide/files/OARX-ManagedRefGuide-Autodesk_AutoCAD_DatabaseServices_Assoc2dConstraintGroup.html) · [Autodesk DIMASSOC 引用字段](https://help.autodesk.com/cloudhelp/2024/ENU/AutoCAD-DXF/files/GUID-C0B96256-A911-4B4D-85E6-EB4AF2C91E27.htm)

复载时分别读取有效几何尺寸和尺寸块的渲染文本。公差试改包含仅编辑一侧界限的情况，以检出固定公差偏移随有效值平移。关联已建立时，再用正常的参数编辑入口核对联动组件是否刷新实际上下限、显示精度及外置或多行说明的位置。

## 夹角及倒角尺寸

AutoCAD 的 `LineAngularDimension2` 通过两条直线定义夹角，`Point3AngularDimension` 使用角顶点和两侧点。角度标注使用 `DIMASSOC` 关联几何，设计量另外控制加工斜边。半径和直径用 `DCRADIUS`、`DCDIAMETER` 支持的圆或弧建立几何关系。核对尺寸弧、两根界线、实际斜边的方向及钝角所处象限。[两线角度标注](https://help.autodesk.com/cloudhelp/2026/ENU/OARX-ManagedRefGuide/files/OARX-ManagedRefGuide-Autodesk_AutoCAD_DatabaseServices_LineAngularDimension2.html) · [尺寸约束类型](https://help.autodesk.com/cloudhelp/2022/ENU/AutoCAD-Core/files/GUID-3208AA9B-A1D0-4541-B045-3D81CF6336C2.htm) · [标注关联设置](https://help.autodesk.com/cloudhelp/2025/ENU/AutoCAD-LT/files/GUID-D77085A3-6E4C-4C18-AD70-21F54ED72492.htm)

成对倒角的两侧共用夹角。相邻倒角可分别驱动，台阶宽度和直径需要单独匹配纸面的界线和局部比例。用名义角和偏差控制斜边，用两条关联引导线重建原生角度对象。角度标注使用 `DIMADEC`，线性标注使用 `DIMDEC`。校验时分别读取实际斜边向量夹角、渲染块的角度读数及公差。匿名引导线排除在零件轮廓统计之外。[角度精度及单位 DXF 字段](https://help.autodesk.com/cloudhelp/2026/ENU/AutoCAD-DXF/files/GUID-A85E8E67-27CD-4C59-BE61-4DC9FADBE74A.htm)

## 从二维几何生成独立三维 DWG

引擎命令 `BUILD3D` 从验证过的名义二维 DWG 读取视图比例、实体句柄及参数值。旋转以正 X 方向为轴，等厚拉伸以正 Z 方向为深度。两种方式均以毫米保存到新的数据库。

| 图纸依据 | 配方和原生接口 |
| --- | --- |
| 闭合的轴向半剖面及中心线 | `part_3d.section_view`、`revolve_ids`。读取闭合二维轮廓，经 `Region.CreateFromCurves` 和 `Solid3d.CreateRevolvedSolid` 旋转一整周，多块材料做 `BoolUnite`。 |
| 等厚端面、厚度与贯穿孔 | `part_3d.extrude` 指定 `profile_id`、`height` 和可选 `cutout_ids`。`Solid3d.CreateExtrudedSolid` 成形，`BooleanOperation(BoolSubtract)` 切孔，并比较移除体积。 |
| 已标定的回转件特征 | `drills` 用同一剖面的 `axis_line_id`、`dia_var`、孔数和方位角。`toothed_features` 按齿数、分度圆、基圆、齿顶根径、齿厚、轴向范围和导程构造齿形。`revolve_grooves` 引用局部轮廓和轴向位置，`end_chamfers` 定义端部倒角。用从本图核实的数据填写。 |
| 复核实体文件 | `Database.SaveAs` 后在另一个 AutoCAD 进程运行 `GEARBOTCHECKSOLID`，遍历模型空间，读取 `Solid3d.MassProperties.Volume`、`GeometricExtents` 和 `Database.Insunits`。成功报告 `solid.count`、`volumeMm3`、`boundsMm`。 |

旋转及拉伸都要求有效的闭合区域。三维文件是当次参数状态的实体。改动二维后如需新版三维，应按新尺寸重新生成；复载测得的体积和边界用来核对交付，轮齿精度、局部倒圆或铸造外形仍取决于图纸证据与配方范围。[闭合曲线生成面域](https://help.autodesk.com/cloudhelp/2026/ENU/OARX-ManagedRefGuide/files/OARX-ManagedRefGuide-Autodesk_AutoCAD_DatabaseServices_Region_CreateFromCurves_DBObjectCollection.html) · [旋转实体接口](https://help.autodesk.com/cloudhelp/2026/ENU/OARX-ManagedRefGuide/files/OARX-ManagedRefGuide-Autodesk_AutoCAD_DatabaseServices_Solid3d_CreateRevolvedSolid_Entity_Point3d_Vector3d_double_double_RevolveOptions.html)
