# GearBot

旧版 GearBot 是 Windows 上的工程图与传动系统工作台。项目可以设置默认技能，本轮明确提出的任务优先。PDF 转 DWG 与 MASTA 建模各自维护技能、工具与交付流程。对话支持直接粘贴图片。

- 矢量 PDF 转换为可编辑二维 DWG，并内置 **6 阶段纯通用参数化流水线**（零单图硬编码）：支持全转曲单笔画字形（Chamfer + p96 Hausdorff）、分段弧组合 `Ø` 符号、堆叠上下限与 `Tol_State` 公差切换、`DIMBREAK` 断口界线续接、分裂引线拼接、600-DPI 缩印多比例推导、Kasa 最小二乘端面圆拟合、主↔侧双向直径/极角/斜面/局部放大跨视图耦合、同视图尺寸链与关联 `HATCH` 剖面线自动升级，以及桌面端 `GearBotDimensionLive.dll` 原生直改实时同步与独立冷重开闭环复核。更复杂的自定义视图或三维实体可按图纸证据补充配方。
- MASTA 14 建模、复载验证、三维预览和模型版本管理。
- 对话通过标准输入输出直连 Codex app server，沿用本机 ChatGPT 登录。

[工作台使用说明](使用说明.md) · [通用参数化引擎架构](src/skills/pdf-to-dwg/references/general-parametric-pipeline.md) · [二维及三维配方](src/pdf_dwg/配方说明.md) · [AutoCAD 接口](src/skills/pdf-to-dwg/references/autocad-api.md)

## 从源码运行

使用 Windows x64、Node.js 24+、Python 3.12+、WebView2 Runtime 和 .NET Framework。DWG 工作流需要本机 AutoCAD 及匹配的 .NET 运行时。MASTA 工作流需要本机 MASTA 14 和对应模块许可。先在 Codex 中用 ChatGPT 账号登录。GearBot 无需配置外部 API Key。

在仓库根目录打开 PowerShell。

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
$env:GEARBOT_PYTHON = (Resolve-Path .\.venv\Scripts\python.exe).Path
$env:GEARBOT_DATA_DIR = Join-Path $PWD 'gearbot-data'

powershell.exe -NoProfile -ExecutionPolicy RemoteSigned -File .\desktop\build.ps1
wscript.exe .\GearBot.vbs
```

桌面构建脚本首次从 NuGet 下载指定版本的 WebView2 SDK。执行 `node src/server.mjs` 可只启动本机工作台服务。若从文件管理器双击 GearBot.vbs，进程使用 Windows 当前环境与已安装运行时。

| 设置项 | 用途 |
| --- | --- |
| GEARBOT_PYTHON | Python 可执行文件的绝对路径。默认优先查找本机 Codex 附带的 Python。 |
| GEARBOT_CODEX_EXE | 指定 Codex CLI。桌面启动器优先查找已安装的 Codex 桌面版和 PATH 中的 CLI。 |
| GEARBOT_DATA_DIR | 项目、对话和应用设置的根目录。默认使用 %LOCALAPPDATA%\GearBot。开发时可以指定独立目录。 |
| PDF2PARAM_CAD_DIR | 指定含 accoreconsole.exe 的 AutoCAD 安装目录。默认查 Windows 注册表。 |
| GEARBOT_CAD_CATALOG | 可选的本机受信任图纸配方库，建议使用绝对路径。 |

配方库可以包含 drawing-regions.json 和 recipes 目录。前者以 PDF 的 SHA-256 为键，保存该图纸的 profiles 或 outline_regions。完整配方存为 recipes/<sha256>.json 或 recipes/<sha256>.yaml，并在 source_sha256 中记录同一指纹。新图纸可直接走通用流程，也可以通过项目内的 JSON 配方补充。配方库和项目资料保存在本机。

## 协作验证

```powershell
node --test 'tests/*.test.mjs'
$env:GEARBOT_CAD_TEST = '1'
node --test tests/pdf-dwg.test.mjs tests/unseen-upload.test.mjs
```

常规测试验证项目管理、技能路由和交付接口。AutoCAD 测试使用合成图纸，覆盖新图导入、标注排版、原生参数联动与复载。需要检查真实 Codex 登录时，可用 GEARBOT_LIVE_TEST=1 运行 tests/app-server-live.test.mjs。涉及许可软件和登录的测试按所需环境启用。

协作分支提交通用实现、合成样例与对应测试。客户图纸、真实生产配方、项目数据和生成的 DWG 保存在各自的本机目录。
