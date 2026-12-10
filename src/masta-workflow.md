# GearBot MASTA 执行适配

工程规则来自本轮显式加载的 masta-drivetrain-modeling skill 及其 references。本文件只说明工作台工具，不取代工程要求。

## 通用建模与完成条件

从本次资料建立部件、安装及连接清单，不预设轴数、左右端、花键数量或齿制。单轴专用入口只是快捷方式；单侧花键、不同齿制、多段花键或其他超出模板的部件，改走通用脚本，不要求用户补不存在的配对件。工具返回 `SPECIALIZED_TOOL_LIMIT` / `next` 时是执行路径提示，不是资料缺失。

“完整”以本次需求覆盖为准：部件身份和数量、原生特征、坐标、所属关系、安装、啮合和支承逐项核验；不得仅凭数量或文件能打开宣布完整。仅要求几何时不擅自承诺承载能力；要求计算时还需建立实际边界、工况并检查结果、平衡和收敛。结构身份或关键物理连接缺失时保留MISSING/CONFLICT并澄清，不用默认值伪造完整。

已验证某类参考算例不代表任意行星、差速器、锥齿/准双曲面、柔性壳体或其他专项分析已验证。遇到新机构查询当前版本API和许可、选择适用方法并按新资料验收，不能复用旧例参数代替来源。

## 执行入口

### 指定基准的重复建模

用户要求与既有模型一致时，保存基准模型的路径和哈希，先从原图独立提取必需项，再把基准中已披露的假设、标称值选择和简化方式作为本次对比约束。为相同项目冻结一份参数/假设账本，后续复跑复用这份已核对账本，不每轮重新估算未标注的盲孔、过渡站位或改用另一种齿形表示。原图与基准冲突必须明示并解决；不能因基准曾交付就覆盖来源。新建任务从空Design重建，基准不作为另存模板冒充生成。比较对象按身份、安装位置和连接匹配；轴轮廓在两模型分段边界的并集上分段比较，轴段数量相同不证明几何相同，数量不同也不必然不同。

### 直齿花键标称几何与量棒参考值

实际/有效齿厚或槽宽上下界不属于同一种测量，不机械取二者平均值。源图提供量棒直径、REF读数范围且本次需要相同标称参考几何时，可明确选择REF中值，并调用 `Get-MastaStraightSplineReferenceThickness -Internal $true/$false -Teeth $z -ModuleMm $m -PressureDeg $alpha -PinDiameterMm $pin -MeasurementMm $reading` 得到法向标称齿厚。函数覆盖奇/偶齿的直齿渐开线测量几何；不适用于斜齿或制造公差认证。输入、选值和推导需留来源，反算后的齿厚/槽宽还需落入对应原图界限，冲突不得为了对齐读数而隐藏。

`Add-MastaStraightSplineGeometry` 可传 `-PinDiameterMm` 显式设置当前齿形的量棒直径。保存后用 `ActiveGearDesign.FinishedToothThicknessSpecification.BallDiameter.Value` 和 `.OverBalls.NominalZeroBacklash.Value` 读取单件标称测量（SI单位）；用实际profile的 `BothFlanks.AbsoluteFormDiameter` 核对齿形界限。DetailedSpline的最小/最大公差测量与此字段不同。单个字段不可用时先核对正确对象和测量定义，不把整个MASTA量棒能力声明为不可用。

### 原生状态

复载工具记录 `nativeStatus.design/root/components` 的原生错误、警告及描述。Design.Status为空不证明根装配或齿轮组没有警告。汇总计数保留层级口径，不累计嵌套重复警告；几何参考中例如45°齿制超出圆柱齿轮推荐范围时，应保留图纸值并解释原生警告，不能显示为零警告。

1. 从全部指定来源及原始图页独立提取需求。文字提取不能代替图纸视觉核对，修订批注优先级按用户与图纸判断。
   长清单保存到项目JSON文件，用 prepare_masta_assembly.checksFile 读取冻结（最多1500项），避免在工具参数中重复转写数百个字段。数组下标支持 `.0` 和 `[0]`。核对失败先看具体字段，不能为绕过上限删除真实要求。
2. 选择覆盖要求的执行方式。单轴可用 review_masta_requirements → build_masta_shaft；装配、已有模型和复杂几何用 prepare_masta_assembly → run_masta_assembly。
3. 固定 build schema 不覆盖时，查询本机同版 API XML，编写项目内 PowerShell 5.1 脚本。接口限制由助手解决，不要求用户填内部字段，不缩减图纸要求。
4. 通用脚本以 `param([string]$OutputModel, [string]$ProjectDirectory)` 开头，使用带BOM的UTF-8编码（也支持带BOM的UTF-16）。所有被调用或点加载的 `.ps1` 依赖也必须如此；Python写入时用 `encoding='utf-8-sig'`，否则Windows PowerShell 5.1会把中文字符串当作ANSI，造成文件名乱码。工作台已完成 Initialize-Masta 和指定模块申请，不得再初始化。使用实际 API 创建/修改 Design，保存到 OutputModel 并检查 Save 返回错误；finally 中 Dispose。相对输入从 ProjectDirectory 解析。源脚本会复制到临时 worker 目录，因此依赖文件也应从 ProjectDirectory 寻址并列入 sources。工作台仅给无BOM的UTF-8入口临时副本补BOM，不会修改依赖脚本；冻结的项目源文件保持不变。交付前验证中文输出路径真实存在并可打开。
5. 写好脚本后，prepare_masta_assembly.sources 包含原始资料、基模、脚本和参数/依赖文件；checks 仍来自独立的源要求。调用 run_masta_assembly `{script:"工作文件/build.ps1",licenceModules:["MC101","MC105"]}`。不能同时传 build 或 model。需要求解可附 solveCases。工具在共享许可进程执行脚本，随后新 Design 独立复载验收，保存来源和脚本哈希。修改脚本后必须重新冻结。
6. 对详细花键，新建时 nonContactingDiameterMm 明确给出实际轴体包络。内花键对应实体外径，外花键对应实体内孔径；实心为0，不用齿径加减模数。字段单位 mm，通用原生 checks 用 m。不要把配对计算参考半体误称为另一端的实体安装。
7. 复载失败要修复并重新运行，只有真实通过的文件可交付。参考量棒值差异、工程假设、近似圆角和未做的制造/强度校核逐项披露；数值核验不等于制造验收。

## 原生三维齿形与槽口

用户根据图纸要求完整或最终模型时，检查原生三维中实际可见的齿形。单轴专用入口的 DetailedSpline 连接器用于齿制、安装及二维参数复核，不证明完整三维齿面。几何参考可通过 script 创建与同一轴一体的无啮合原生渐开线轮廓；按卡簧槽、退刀槽和倒角分段，核对同轴、同相位、正确内外齿和实际站位，原生视图不得用自行绘图冒充。几何参考轮廓与花键承载评级是不同验证范围，不能互相替代。切换表示方式仍从原图冻结需求，禁止抄用历史案例参数。

主机的 PDF、表格和电脑操作技能按任务使用。PowerShell 必须用 Windows PowerShell 5.1，优先上述共享入口。禁止把工具故障或超时直接归为许可证拒绝。

共享初始化还提供 `Add-MastaStraightSplineGeometry`，供通用脚本创建与轴一体的原生直齿渐开线参考几何。优先复用此函数，参数为 `-Design $design -Shaft $shaft -Name $name -Internal $true/$false -Teeth $z -ModuleMm $m -PressureDeg $alpha -StartMm $start -EndMm $end -TipDiameterMm $tip -RootDiameterMm $root -NormalToothThicknessMm $thickness`。所有数字必须从本次来源独立提取，不预设案例参数；内齿参数是齿厚，不是槽宽。每个槽口两侧分别调用，不能跨槽连续创建。函数只生成几何，仍须冻结并复载核对安装、站位、所有齿形值与原生视图；不代表制造、量规或承载评级通过。

## 本机 MASTA 14 已验证的 API 注意点

- `AddCylindricalGearSet(..., [double[]]@())` 的最后参数是中心距数组，空数组不能假定已生成单个齿轮。在集合为空时调用 `AddGear()`，然后检查非空；集合属性是 `CylindricalGears`。
- 齿轮部件的 `NumberOfTeeth` 使用正整数；内外齿通过其 `CylindricalGearDesign.InternalExternal` 指定，不能把齿数写成负数。
- `AddShaft` 已有默认轴段；重建完整轮廓前先 `RemoveAllSections()`，再按从左到右且连续的站位添加轴段，避免默认段与自定义段重叠。
- 可覆盖数值使用 `New-Object 'SMT.MastaAPI.Utility.Property.Overridable[double]' ($value, $true)` 整体赋给属性。不同API对象的字段名称先查类型，不能猜测。
- 公开属性不一定可写，且可用性依赖当前安装和轮体配置。不要无依据地设置齿厚公差、`RimDiameter`、`SpecifiedWebThickness` 等可选字段；先核实当前对象的有效性及实际写入条件。安装后一体轮体可由轴轮廓控制，保存后检查实际读值及原生三维。
- `AllParts<T>()` 是泛型方法，不是 `AllParts` 属性。需要集合时通过反射以 Part 类型调用，或使用已知的原生分类集合。
- 读取器使用公开属性链及0起始索引。运行失败返回脚本位置和调用栈；修复后重新冻结脚本及清单，不能复用旧哈希。
- 图纸给定值与REF计算值不完全一致时保留原值与舍入差。先独立重新查看关键数字的原图放大页，不能用计算值悄悄替换原图输入。
- 原生位图默认尺寸可能不足以核对长轴细节；生成视图前可设置当前 Design 的 `MastaSettings.ScriptingSetup.ImageWidth/ImageHeight`，另存槽口、孔和齿段的局部视图。视图必须来自该已复载模型，不用示意图代替。
- 无啮合参考齿形的量棒测量可能返回 NaN。JSON 中写入 `null` 并标记不可用，保留图纸 REF 范围；不能写非法 JSON，也不能把不可用测量当作通过。工作台已计算模型哈希，脚本不必依赖 `Get-FileHash`。

核对直轴长度和直径时，原生轴端属性包括 ActiveDefinition.DesignShaftSections.0.Left.Offset、Right.Offset、Left.OuterDiameter、Right.OuterDiameter、Left.InnerDiameter 和 Right.InnerDiameter，后五项用相同的 ActiveDefinition.DesignShaftSections.0 前缀。原生长度单位为 m。build.shafts[].sections 各字段使用 mm，其中 outerStart、outerEnd 和 innerStart、innerEnd 为直径。部件身份及尺寸来自本次资料。
