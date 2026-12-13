# 照影 · PortraitLab

照影是一款在 Windows 本机处理人像照片的开源软件。它保留原片，允许在同一画布上完成显影、修片、塑形、布光和导出。

**main 分支为 0.8.0-dev 开发版。** RAW 显影、中性灰精修、16 位 TIFF 和新版操作界面已进入源码。[公开下载的 0.7.0 分享包](https://github.com/ymsl56422839-cmd/portraitlab/releases/tag/v0.7.0) 仍使用上一版编辑器，支持常规图像导入和 8 位 PNG 导出。

[下载与启动](#下载与启动) · [修片流程](#修片流程) · [模型与设备](#模型与设备) · [开发与构建](#开发与构建) · [验证记录](#验证记录) · [来源与许可](#来源与许可)

## 下载与启动

1. 在 [0.7.0 发布页](https://github.com/ymsl56422839-cmd/portraitlab/releases/tag/v0.7.0) 下载全部 Part ZIP。每份都是普通 ZIP，逐份解压到同一个父目录，合并同名的 `PortraitLab-0.7.0-Windows-All-in-One` 文件夹。完整的单个 All-in-One ZIP 只需解压一次。
2. 在 Windows 10 或 11 x64 上选择可写的本地目录。支持中文和空格路径。保留完整文件夹，双击 `PortraitLab.exe`，首次运行时阅读随包组件条款。系统需要 .NET Framework 4.6.2 或更新版本。
3. 分享包包含 Python、五个模型、网络代码、PyTorch、CUDA 用户态运行库、VC 运行库和固定版 WebView2。使用 CPU 无需另装显卡工具。使用 NVIDIA GPU 需要系统提供兼容驱动。

**转发时请发送干净的发行包。** 个人使用过的程序目录可能含有照片、编辑记录、导出作品和浏览器资料。升级时单独解压新版本，旧版编辑记录不会自动迁移。已有工作库可能引用原目录的绝对路径，移动前请先备份并验证。

## 修片流程

下列操作以 0.8 开发版为准。将文件拖到中央画布，或在照片库中导入。移除照片只影响库内记录，外部原片保持不变。

| 模块 | 常用操作 | 需要留意 |
|---|---|---|
| 显影 | 导入 JPEG、PNG、TIFF、WebP 或受支持的相机 RAW。调整白平衡、曝光、高光、阴影和黑白场 | RAW 支持相机、自动、自定义和吸管白平衡。重新显影可撤销，并会重建用过的分析，旧瑕疵候选、修补范围和相关痘印调整需重新确认 |
| 修片 | 首次使用人像专项时准备照片。调整均肤、质感、泛红、反光、眼周和色彩 | 通用、长者、成人、少年各 8 个预设，可搜索、调强度或批量套用。分类由用户选择，不自动推断年龄 |
| 瑕疵修补 | 在原尺寸下勾选候选，漏检处可点按或涂抹标记，再提交修补 | 痣、雀斑和妆容可能被误检。清除修补会保留其他调整 |
| 局部与中性灰 | 框选后独立调整并设置羽化。中性灰在处理结果上减淡、加深或恢复，支持直径、柔边、流量和图层强度 | 保护笔刷保留原貌。黑白、增强反差、灰层仅供观察，导出时不写入照片 |
| 塑形 | 按人物调整脸宽、面颊、下颌、下巴和额头，支持左右独立调整、推拉、局部恢复和固定区域 | 固定区域用于限制形变。塑形后在原图视窗标记修补、框选和保护，在结果视窗操作推拉 |
| 光影 | 选择主体、背景或两者，套用 12 组预设或添加方向光、点光、聚光、柔光。拖动画布光源并调整方向、强度、颜色和范围 | 检查边缘和阴影，等待可见图块细化完毕再保留。选择范围的高亮不会导出 |

### 画布、历史与导出

- 单框和双框均可切换原图、滑动对比、处理结果。拖动分隔线查看差异。鼠标悬停某框按 **V** 只轮换该框。滚轮或滑块缩放，按住空格拖动平移。
- 拖动时使用最长边 1280 像素的交互预览。停手后按 512 像素图块细化。确认结果后点“保留调整”，也可“取消草稿”。退出时可保留或放弃草稿，异常中断后可恢复有效草稿。
- **Ctrl+Z** 撤销，**Ctrl+Shift+Z** 重做。右侧底部管理历史与命名快照。画布底部的“全部恢复原图”恢复初次显影并关闭各项调整，已保留的结果可撤销找回。
- 导出可选 8 位 PNG、JPEG 或 16 位 TIFF，均嵌入 sRGB ICC。程序保存导出结果和参数记录，桌面窗口可另选保存路径。高位深输出不会恢复原片已经丢失的细节。

### 处理顺序与边界

显影与修补 → 修片 → 局部调整 → 光影 → 中性灰 → 保护 → 单次逆向塑形 → 编码。细化预览和导出共用原尺寸处理函数。RAW 先解码为 16 位线性 sRGB，工作图采用 float32 线性 RGB，值域限定在 0 到 1。AI 和屏幕显示使用单独的 8 位代理。自定义色温使用日光近似，具体相机和压缩方式会影响解码支持。

中性灰使用 50% 灰柔光层。光影根据相对深度估算法线，用分区蒙版和羽化控制照明范围，保留原有构图。原片投影可能仍在，过曝区域和真实遮挡无法完全重建。二维塑形可能牵动邻近发丝和背景。皮肤专项一次选择一位人物，换人前先恢复当前修片。

## 模型与设备

打开顶部“模型与计算设备”检查权重、网络代码和推理环境。下列五个文件采用 Apache-2.0，位置相对于 `Data/models/`。权重随 0.7.0 分享包提供，源码库记录来源与校验值。

| 文件 | 用途 | 依据 |
|---|---|---|
| `analysis/face_landmarker/face_landmarker.task` | 五官定位、面部保护与塑形 | [MediaPipe 模型卡](licenses/mediapipe/provenance.json) |
| `analysis/selfie_multiclass/selfie_multiclass_256x256.tflite` | 主体、皮肤、头发与背景分区 | [MediaPipe 模型卡](licenses/mediapipe/provenance.json) |
| `analysis/lighting/depth_anything_v2_vits.pth` | 估算相对深度 | [Depth Anything V2 Small](models/lighting-manifest.json) |
| `neural/joint_20210926.pth` | 瑕疵候选与局部神经修补 | [ModelScope](licenses/modelscope/provenance.json) |
| `neural/pytorch_model.pt` | 神经均肤 | [ModelScope](licenses/modelscope/provenance.json) |

- **检查失败**时先核对分包是否解压齐全，再重新检查模型与设备。文件完整、运行库加载成功和照片推理成功应分别验证。需要补齐模型时可在软件中选择下载。
- **设备选择**支持自动、CPU、NVIDIA GPU。CUDA 加速神经修补、均肤与深度推理。像素合成、几何采样和编码使用 CPU。AMD、Intel 或驱动不兼容时可选 CPU。建议大图处理配备 32 GB 内存。已测试 RTX 5060 Ti 16 GB，尚未实测 4070 Ti 12 GB 或确定统一最低显存。
- **工作资料**包括 `Data/photos`、`Data/state.json`、`Data/drafts.json` 和 `Data/exports`。`Cache` 中还可能保存许可回执和网页偏好。备份前先退出程序，保留整个工作库和个人设置。
- **网络与隐私**方面，图像计算在本机执行，服务仅监听 `127.0.0.1`。下载模型和 WebView2 的 SmartScreen 等服务可能联网。尚未对所有组件做完整抓包审计。

## 开发与构建

应用入口位于 [experiments/portraitlab_v2](experiments/portraitlab_v2)，桌面启动器为 [V2Launcher.cs](packaging/V2Launcher.cs)。顶层 `portraitlab/` 保留共享模块与经典实现，`web/` 是旧界面。请从仓库根目录在 Windows x64、Python 3.12 的独立虚拟环境中执行以下命令。

```powershell
python -m pip install -r requirements-dev.txt
python -m pip install --no-deps --require-hashes -r requirements-raw.lock.txt
python -B -m pytest experiments/portraitlab_v2/tests tests/test_v2_share_builder.py
```

RAW 依赖锁针对该平台的安装包。独立组件目录可用 `PORTRAITLAB_RAW_DEPENDENCIES` 指定，桌面程序读取 `components/raw`。设置 `PORTRAITLAB_TEST_RAW_SAMPLE` 可指定本地测试原片。准备好模型与独立 AI 环境后，替换下列路径启动开发服务。

```powershell
python -B -m experiments.portraitlab_v2.server --data DATA_DIR --port 18891 --analysis-models ANALYSIS_MODELS --ai-python AI_PYTHON --neural-models NEURAL_MODELS --vendor MODELSCOPE_DIR
```

1. 按[模型说明](licenses/V2_MODELS_NOTICE.txt)与校验清单准备依赖。分析和神经模型目录分别对应 `Data/models/analysis`、`Data/models/neural`，网络代码位于 `vendor/ModelScope`。权重、开发者配置和测试照片不得混入源码包。
2. 用 [v2_build_launcher.py](packaging/v2_build_launcher.py) 和[锁定的 SDK](packaging/webview2.lock.json) 构建桌面入口。浏览器运行时须独立准备。使用 [build_v2_share.py](packaging/build_v2_share.py) 的 `build --help` 查看组件目录参数，显式指定 `--raw-components`，先执行 `build --plan` 检查文件清单。
3. 在新目录执行 `build`，用 `verify` 核验不可变文件。用 [v2_launcher_smoke.py](packaging/v2_launcher_smoke.py) 的 `--package`、`--work` 和 `--desktop` 测试独立启动、中文目录、端口冲突、单实例、保存与退出。用真实照片核对模型推理、原尺寸预览和导出。
4. 复核对应源码、组件来源、许可证和通知后，使用 `archive` 生成完整 ZIP 或 GitHub 普通 ZIP 分包。分享前重新解压验证，排除个人照片、编辑记录、账号、缓存和日志。0.8 的二进制再分发仍需完成下方 RAW 许可核查。

## 验证记录

| 阶段 | 主要变化和验收范围 |
|---|---|
| 0.1 至 0.3 | 经典区域分析、修肤、批处理、IC-Light 实验和 Windows 便携版。验证了本地浏览器流程、真实样片、中文路径和升级 |
| 0.4 至 0.6 | 引入确定性布光、主体与背景分区、局部框选、分组预设、取样点修和塑形。旧预设按亮度统计和蒙版调整，早期预设数量与 V2 不同 |
| [0.7.0](https://github.com/ymsl56422839-cmd/portraitlab/tree/v0.7.0) | V2 编辑器和完整模型包。编辑器及构建器 185 项通过，旧源码回归 430 项通过、5 项跳过。另完成 18 项真实图像验收，覆盖 CPU 与 GPU、手动修补和预览与导出一致性 |
| 0.8 开发版 | 2026 年 12 月 11 日的记录包含 290 项后端及构建测试、8 个子测试和 114 项界面检查。实测 Canon 40D sRAW CR2 与 Kodak DC50 KDC。约 3900 万像素人像组合调整后抽查的 4 个原尺寸图块与 PNG 一致，TIFF 保留有效 16 位精度和 ICC |

少量实片无法代表不同肤质、光线、硬件和相机。尚未覆盖全部 RAW 变体、真实数位板压感或全新 Windows 环境。没有相同原片和条件下的竞品成片对照，不能据此判断画质优劣。

## 来源与许可

应用集成代码采用 [AGPL-3.0-only](LICENSE)。项目的非商业研究目的不会对 AGPL 代码附加用途限制。提供程序或修改后的网络服务时，应按许可证履行对应源码等义务。请保留署名、修改说明、模型卡和各组件的原始许可。

| 来源 | 用途与许可 |
|---|---|
| [RapidRetouch](https://github.com/crispin81/RapidRetouch/tree/d6f9a848fa5ba5628239b568777c5be3e7851a8e) | Chris Cork 的经典修片引擎，AGPL-3.0-only。修改了 MediaPipe 中文路径加载和[供体纹理点修](licenses/SPOT_REPAIR_NOTICE.txt)，保留原始署名 |
| [MediaPipe](https://github.com/google-ai-edge/mediapipe)、[Depth Anything V2](https://github.com/DepthAnything/Depth-Anything-V2) | 使用 MediaPipe 0.10.21 和 Depth Anything V2 Small，许可及固定版本见上表。Base、Large、Giant 的权重许可不同 |
| [ModelScope](https://github.com/modelscope/modelscope) | Alibaba 与贡献者的皮肤修整网络和两个检查点，Apache-2.0。参考 Lei 等人的 ABPN 工作，CVPR 2022。照影实现候选确认、蒙版、历史和合成 |
| [rawpy](https://github.com/letmaik/rawpy/tree/v0.28.0)、[LibRaw](https://github.com/LibRaw/LibRaw)、[tifffile](https://github.com/cgohlke/tifffile) | rawpy 0.28.0 采用 MIT，LibRaw 0.22.2 选用 LGPL-2.1，tifffile 2025.6.11 采用 BSD-3-Clause。详见[固定来源](licenses/raw/provenance.json)和[分发说明](licenses/raw/NOTICE.txt) |
| [IC-Light](https://github.com/lllyasviel/IC-Light) | 早期实验改编自 Lvmin Zhang 等人的 Apache-2.0 代码，采用自有局部任务和 MediaPipe 蒙版。IC-Light FC 及 Realistic Vision v5.1 权重另受 [CreativeML OpenRAIL-M](licenses/CreativeML-OpenRAIL-M.txt) 第 5 节及附件 A 限制。[原始声明](licenses/provenance.json)保留供审查。V2 不附带这些权重或 BRIA |
| [WebView2 SDK](licenses/webview2/provenance.json)、[固定版浏览器](licenses/webview2-runtime/provenance.json)、[VC++](licenses/microsoft-vc/provenance.json)、[NVIDIA](licenses/nvidia/provenance.json) | SDK、浏览器、VC 运行库、CUDA 和 cuDNN 分别适用各自条款。Python、PyTorch 和[其他依赖](licenses/runtime-extra/provenance.json)同样保留原许可 |

**RAW 二进制发布前**需落实 LibRaw 对应源码、构建材料和动态库替换权利，并核实 `vcomp140.dll` 的可再分发来源。仅给出上游链接不能替代所需材料。详细的版权、上游修订和修改说明见[第三方声明](THIRD_PARTY_NOTICES.txt)。

界面参考 darktable、RawTherapee、PhotoDemon 和 Pixelitor 的模块、历史和笔刷交互。中性灰依据 [W3C 柔光公式](https://www.w3.org/TR/compositing-1/#blendingsoftlight)实现。StudioLight 和 LG_Relight 用作布光研究参考，LaMa、LBM、IntrinsicAnything 等候选未作为现有模型交付。工作流参考、应用源码和模型权重的许可须分别核实。
