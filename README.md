<div align="center">

# 跑团Studio

**跑团语音实时转文字与发言人归属工作台 · 完全本地离线运行**

把线下围桌讨论或线上语音房里的声音实时变成可校对的跑团文字 Log，自动标出骰点与理智检定，分清是谁在说话，收团一键导出。

![平台](https://img.shields.io/badge/平台-Windows%2010%20%2F%2011-blue?style=flat-square)
![本地离线](https://img.shields.io/badge/识别-100%25%20本地离线-success?style=flat-square)
![Python](https://img.shields.io/badge/Python-3.12-blue?style=flat-square)
[![Release](https://img.shields.io/github/v/release/asax70/PaoTuanStudio?style=flat-square&color=orange)](https://github.com/asax70/PaoTuanStudio/releases/latest)

</div>

<p align="center">
  <img src="docs/screenshots/light-workbench.png" alt="跑团Studio 工作台" width="96%">
</p>

<details>
<summary>查看更多截图：深色主题 · 声纹归属 · 模型面板 · 冰湖彩蛋</summary>
<br>
<p align="center">
  <img src="docs/screenshots/dark-workbench.png" alt="深色主题" width="48%">
  <img src="docs/screenshots/voiceprint-light.png" alt="声纹自动归属" width="48%">
</p>
<p align="center">
  <img src="docs/screenshots/model-selection-light.png" alt="模型选择面板" width="48%">
  <img src="docs/screenshots/frozen-lake-light.png" alt="闲置冰湖小动画" width="48%">
</p>
</details>

---

## 为什么用它

- **完全本地离线**：识别用 [sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx) 流式 Zipformer（中英双语 int8），声纹用 3D-Speaker CAM++。音频只在本机流转、识别过程不联网；原始录音**默认保存为本地 WAV**，也可一键关闭（绝不上传任何服务器）。
- **线上线下都接得住**：本机麦克风围桌录音、Windows WASAPI「系统声音内录」（KOOK / QQ 语音 / 腾讯会议等都能录，无需外放），以及 **Oopz 语音房按人分路监听**。
- **发言人分得清**：
  - 线下：可**手动指定身份**（选谁说谁），也可先注册声纹再**自动识别人**；
  - Oopz：支持**全场分轨并行识别**（录全场、每人独立音轨各自转写、直接标平台昵称，不靠声纹猜、抢话不串音色），也可选单人源或混音+声纹；
  - **机主自己也开麦玩**：支持「远端语音 + 我的麦克风」**双路混采**同时进转写，自己和队友的台词都不漏。
- **为跑团设计的细节**：自动识别「骰点 / 理智（SAN）」标签并计数、中英混说（`d100`、`San check`）、实时字幕、点击即改字并标「已校对」、Markdown / TXT / JSON 一键导出。
- **原音留存与一句话回听**：默认把采集到的原始声音同步存为 WAV（16kHz 单声道，约 110 MB/小时），与文字 `t0` 时间戳对齐；点任意段落旁的喇叭即可回听那句话的原声（Oopz 分轨并行下优先播该成员的独立声轨，多人抢话也能听清）。支持在线试听整段、下载全场 WAV 和分轨，关闭「保存原录音」开关后不再写新录音且已有文件绝不删除。
- **离线精修重转（Qwen3-ASR-1.7B 大模型）**：跑完一场后可在历史记录点「精修」，滑出右侧精修面板，用高精度离线大模型重新识别已保存的原录音。Oopz 分轨录音自动按成员独立音轨逐人识别并锁定昵称（免声纹分离），混音录音自动匹配已注册声纹；支持专有名词热词（人物/地名/术语），结果另存独立精修稿、不覆盖原实时记录，可一键下载 Markdown。模型在「模型与识别引擎 → 精修重转」统一下载与管理；下载模型后无需额外环境即可用内置 Python（CPU）直接精修，配置可选的 `.venv-gpu` 后自动启用 CUDA GPU 加速（显存约 4.2GB）。
- **不丢档、好迁移**：每段落定和每次编辑立即原子写盘；每次启动自动备份最近 10 份快照；**代码绝不删除你的主存档**。
- **顺手的界面**：AI Studio 风格三栏布局，浅色 / 深色 / 跟随系统主题，模型抽屉一键下载校验模型，还有闲下来会结冰滑冰的「冰封湖」小彩蛋（可一键关闭）。

---

## 快速开始（Windows 10 / 11 64 位）

### 方式一：便携压缩包（推荐，无需安装 Python）

1. 前往 [**Releases 最新发布页**](https://github.com/asax70/PaoTuanStudio/releases/latest) 下载 `PaoTuanStudio-v*-windows-x64-portable.zip`。
2. **完整解压整个压缩包**到本地目录（**建议纯英文路径**，例如 `D:\TableLog\`）。不要只在压缩软件预览窗口里双击文件。
3. 双击文件夹里的 **`start.bat`**，稍候会自动在浏览器打开 `http://127.0.0.1:8750` 工作台。

> **关于首次启动**
> - **内置模型版**：压缩包已包含语音模型（约 189 MB）与声纹模型（27 MB），解压即用，首次启动**不需要联网下载模型**。
> - **精简版**：若 Release 同时提供不含模型的精简包，首次运行 `start.bat` 会自动从国内镜像下载模型并校验 SHA-256（只下一次，之后永久离线可用）。
> - 第一次双击若弹出 Windows SmartScreen 蓝色提示，点 **「更多信息」→「仍要运行」**（开源代码与内嵌 Python 未购买商业签名证书，属正常现象）。

### 方式二：从源码运行（适合二次开发）

1. 安装 **Python 3.12**（安装时勾选 *Add Python to PATH*）。
2. 克隆仓库并双击 **`start.bat`**：脚本会自动创建 `.venv`、从清华镜像安装依赖并启动服务（首次自动下载模型）。
3. 也可以手动执行：

   ```bash
   py -3.12 -m venv .venv
   .venv\Scripts\python -m pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
   .venv\Scripts\python run.py
   ```

### 运行要求与命令行参数

- 系统：**Windows 10 / 11 64 位**（内录依赖 WASAPI 环回；麦克风采集跨平台可用）。
- 使用 Oopz 按人监听需本机装有 **Chrome 或 Edge** 浏览器（后台无头运行，不外放声音）。
- 在 `start.bat` 后可直接追加参数，例如：

  ```bash
  start.bat --port 9000 --strict-port   # 指定端口且被占用时直接报错不顺延
  start.bat --no-browser                # 不自动打开浏览器（只启动后台服务）
  ```

  > 默认只监听 `127.0.0.1`（仅本机访问）。不要用 `--host 0.0.0.0` 暴露到局域网或公网。

---

## 场景速查：该选哪个声音来源和模式？

右侧「录制」页选择即可，录制中来源锁定，停止后可随时更换。

| 场景 | 声音来源 | 同时混入我的麦克风 | 发言人识别方式 | 开始前准备 |
|---|---|---|---|---|
| **线下围桌 · 手动点名** | 本机麦克风 | 无需开 | **手动指定身份** | 点选当前发言人再开口；换人先点身份胶囊 |
| **线下围桌 · 自动分人** | 本机麦克风 | 无需开 | **声纹自动识别人** | 「标注 → 现场录声纹」给每人对着麦录 6 秒 |
| **线上只听不说**（机主是记录者） | `Oopz · 全员混音` 或 `系统声音（内录）` | 关 | **声纹自动识别人** | 给每位队友提前录好声纹（Oopz 成员旁可一键「录声纹」） |
| **线上自己也开麦玩**（机主是玩家） | `Oopz · 全员混音` 或 `系统声音（内录）` | **开**（选你的麦，建议戴耳机） | **声纹自动识别人** | 除了队友声纹，也要用自己的麦克风给自己录一份声纹 |
| **线上 Oopz · 全场录且按平台身份分人**（推荐） | `Oopz · 全场分轨并行（按昵称自动分人）` | 由下方「同时录入我自己的麦克风」独立控制 | **平台昵称固定**（机主标自己填的名字） | 无需声纹！机主说话就开分轨页的麦克风开关并填名字 |
| **只想精确录某一个人** | `Oopz · 某人`（独立音轨） | 关 | 平台昵称固定（无需声纹） | 无需准备，段落直接标 TA 的 Oopz 昵称 |

**小技巧**
- 在录制页点击某个身份胶囊时，若声纹自动开着会自动切回「手动指定身份」，保证你指定谁说就记谁，不被声纹猜人覆盖。
- **先注册声纹**有两种方式：「标注」页的「现场录声纹」直接录 6 秒（无需先产生段落），或点已有段落右侧的声纹图标注册。同名多录几段会自动融合特征、更准。
- 常用快捷键：`Ctrl + Enter` 开始 / 停止记录，`Ctrl + P` 暂停 / 继续，`Enter` 保存行内编辑，`Esc` 取消编辑或关闭弹窗。
- 想不接麦克风先试试效果？点左侧「示例试跑」：一套 37 秒跑团对白演示自动打标签，一套 35 秒双人真人中英混说演示声纹分人。

<details>
<summary>界面一览：三栏结构说明</summary>
<br>

- **左栏（导航）**：现场记录、历史记录（全部存档卡片、打开继续 / 续录 / 导出）、内置示例试跑、导出与快捷跳转；底部切换主题。
- **中间（对话流 + 底部输入区）**：实时字幕预览、逐段 `[mm:ss]` 时间戳、发言人标签与骰点 / 理智徽标、相似度角标、已校对标记；点文字直接改、点发言人改派、右侧图标可注册声纹 / 校对 / 删除段落。
- **右栏（录制 / 标注 / 导出）**：
  - **录制**：声音来源、混入我的麦克风、发言人识别方式、标签与显示开关、字号、Oopz 语音房连接卡片；
  - **标注**：当前发言人与候选名单、声纹自动归属开关与阈值、现场录声纹与已注册声纹管理；
  - **导出**：Markdown（带排版与标签）、纯文本（`.txt`）、结构化（`.json`）一键下载与本场统计。

</details>

---

## Oopz 语音房接入（可选）

Oopz 监听桥以**你自己的 Oopz 账号**作为监听端进入语音频道，订阅每位成员各自的独立音轨（基于社区公开的非官方网关协议）：

- **凭据获取**：登录 `https://web.oopz.cn`，按 `F12` 在控制台运行仓库里的 [`docs/oopz_extract.js`](docs/oopz_extract.js)，把输出的 JSON 粘贴到软件「录制 → Oopz 语音房监听 → 填写凭据」即可（含 `person_uid`、登录签名、`device_id`、RSA 私钥，脚本自动抓取填入）。
- **使用与排障**：域 ID、频道 ID 从 Oopz 网页地址栏复制。完整步骤、凭据过期处理、Token 自动续期与常见问题见 **[docs/Oopz接入指南.md](docs/Oopz接入指南.md)**。

- **全场分轨并行**：连接 Oopz 后，在「声音来源」里选 **`Oopz · 全场分轨并行（按昵称自动分人）`** 即可录全场并按人自动归名。每位成员的独立音轨各自转写、直接标 TA 的平台昵称，最后按时间戳合成一份 Log：不用提前注册声纹，多人同时说话也不串音色；中途进出房自动增删识别路。机主自己也开麦时，选中该来源后开启下方的 **「同时录入我自己的麦克风」** 并填好你的名字（单独一路直接标你的名字）。
- **全场混音 vs 分轨并行怎么选**：纯 Oopz 房间想录全场又要身份准，直接选「全场分轨并行」；只有跨软件语音房（用内录）或明确想用声纹库匹配时才选混音/内录 + 声纹。

> ⚠️ **注意事项**
> - Oopz 接口属于非官方方案，平台更新协议后可能失效；请仅用于你自己参与的跑团记录，尊重他人隐私与平台规则。
> - 监听期间你的账号以监听端身份留在该语音房：如果你在 Oopz 桌面客户端手动切去别的语音频道，可能把监听端顶下线（重连即可）。
> - 凭据文件只保存在本机 `oopz_credentials.json`（已被 `.gitignore` 排除），**不要上传到公开仓库或发给别人**。Oopz 接口属于第三方非官方协议，稳定性受平台策略与接口变动影响；如遇连接失败或昵称显示为「成员+尾号」的情况，可按上方接入指南中的排障表处理。

---

## 隐私与数据安全

- 服务默认只监听 `127.0.0.1`，WebSocket 与模型下载接口校验本机同源 `Origin`（防止恶意网页跨站操控本机录音），不做账号登录，请勿暴露公网。
- 音频识别与声纹计算完全在本机进行，**不上传任何外部服务器**；主工作台零外部字体 / CDN 请求。
- **原录音默认保存在本地** `sessions/recordings/<存档名>/mix.wav`（Oopz「全场分轨并行」还会在同目录 `tracks/` 下为每位成员单独存一条独立声轨）。暂停时不写入，时间轴与文字段落一致；录制中或录制前关闭右侧「保存原录音」开关即可停止写新录音，**已生成的录音文件与文字存档绝不自动删除**（由你自己决定是否手动清理）。
- 文字存档写入 `sessions/*.json`（便携版就在解压目录内），采用临时文件 + `fsync` + 原子替换；启动自动备份最近 10 份文本快照到 `sessions/_backups/`（**只备份文本 JSON，不重复复制体积较大的 WAV 录音**）。
- **便携版数据跟着文件夹走**：`sessions/`、`voiceprints.json`、`settings.json` 都在解压目录内。换电脑整体复制文件夹即可，卸载直接删除整个文件夹。

---

## 常见问题

<details>
<summary>1. 双击 start.bat 闪退，或提示端口被占用怎么办？</summary>
<br>
先看黑色命令行窗口里的文字。默认端口 8750 被占用时软件会自动顺延到 8751、8752…… 并在窗口打印真实地址。若想固定端口或排查多开冲突，可用 <code>start.bat --port 8753 --strict-port</code>。便携版请务必<strong>完整解压后再运行</strong>，不要在 zip 预览窗口里直接双击 bat。
</details>

<details>
<summary>2. 线上语音团「几乎听不到声音」或录不到自己说话？</summary>
<br>
顶部黄色横幅是「无声守望」，持续约 8 秒无有效声音时提醒检查：① 麦克风是否被系统/语音软件静音；② 内录是否选中了正在出声的扬声器对应的 Loopback；③ 如果是纯「内录」或「Oopz 混音」而你自己在开麦说话，因为扬声器不会外放你自己的声音，你的台词会被漏掉——请打开<strong>「同时混入我的麦克风」</strong>。
</details>

<details>
<summary>3. 声纹为什么认错人，或者没自动标名字？</summary>
<br>
声纹基于音色相似度（默认阈值 0.50）：没注册过声纹的人不会被认出；阈值过高容易漏认、过低容易误认，可在「标注」页调整。同一人多录几段（每次 ≥ 1.2 秒清晰说话）能显著提高准确率。<strong>多人同时抢话重叠时</strong>声音混在一起，转写与声纹都会受影响，建议事后点发言人名字手动改派（改派过的段落以后不再被声纹自动改动）。
</details>

<details>
<summary>4. 模型下载失败或想手动校验模型？</summary>
<br>
默认优先 ModelScope 国内镜像，失败自动换镜像重试（ModelScope / hf-mirror / HuggingFace 官方源），支持 <code>.part</code> 断点续传。网络恢复后重新双击 <code>start.bat</code> 即可续传；也可在页面右上模型卡片打开的「模型与识别引擎」面板里点下载与 SHA-256 校验按钮。
</details>

<details>
<summary>5. 没有独立声卡能录线上语音吗？</summary>
<br>
可以。Windows 10/11 自带 WASAPI 回环采集（「系统声音（内录）」），直接截取声卡输出，不需要「立体声混音」驱动，也不用外放给麦克风收音。
</details>

<details>
<summary>6. 原录音存在哪里？占多少磁盘？怎么关闭？</summary>
<br>
保存在 <code>sessions/recordings/存档同名文件夹/</code> 下：<code>mix.wav</code> 是全场混合原音，「全场分轨并行」模式的 <code>tracks/</code> 里还有每位成员的独立声轨。标准 16kHz 单声道 PCM WAV 每小时约 110 MB（分轨声轨另按说话人数占用）。在右侧「录制」设置里关闭<strong>「保存原录音」</strong>即可停止保存后续录音（录制中也可随时关/开），已保存的录音不会自动删除，不需要时手动删对应文件夹即可。
</details>

<details>
<summary>7. 怎么用「离线精修重转」提升记录准确率？（可选大模型）</summary>
<br>
默认实时转写使用轻量流式 Zipformer 保证低延迟；跑完一场后，可以用离线大模型 <code>Qwen3-ASR-1.7B（int8）</code> 对已保存的原录音做事后精修。<br><br>
<strong>零额外环境（内置 CPU 直接跑）</strong>：打开左上角「模型与识别引擎 → 精修重转」，下载约 2.5 GB 的精修模型（支持断点续传与 SHA-256 校验）。下载好后，在历史记录有原录音的卡片点「精修」（或在「导出」页点「离线精修重转」），右侧滑出精修面板，确认热词后点开始即可。软件会自动使用内置的 Python 与 <code>sherpa-onnx</code> 环境以 CPU 模式精修（实测约为 2 倍实时速度）。<br><br>
<strong>可选：启用 NVIDIA GPU（CUDA）加速</strong>：如果电脑有 N 卡并希望更快（或减轻 CPU 负担），可在项目根目录用 Python 3.12 搭建独立环境 <code>.venv-gpu</code>（不会影响实时转写环境），搭建后精修面板会自动检测并切换为 GPU 加速（也可手动在面板内选择设备）：
<pre><code># 前置条件：电脑装有官方 Python 3.12（64 位，非嵌入式压缩版），在项目根目录执行
py -3.12 -m venv .venv-gpu
# 2. 安装 GPU 版 sherpa-onnx 与依赖（Windows x64 + Python 3.12 官方 CUDA 12 / cuDNN 9 包）
.venv-gpu\Scripts\python.exe -m pip install numpy "https://hf-mirror.com/csukuangfj2/sherpa-onnx-wheels/resolve/main/cuda/2.0.4/sherpa_onnx-2.0.4+cuda12.cudnn9-cp312-cp312-win_amd64.whl"
# 3. 安装 CUDA 12 与 cuDNN 9 运行库（无需单独安装庞大 CUDA Toolkit，国内 PyPI 镜像即可）
.venv-gpu\Scripts\python.exe -m pip install nvidia-cuda-runtime-cu12 nvidia-cublas-cu12 nvidia-cufft-cu12 nvidia-curand-cu12 nvidia-cuda-nvrtc-cu12 "nvidia-cudnn-cu12&gt;=9,&lt;10"</code></pre>
精修稿保存在 <code>sessions/recordings/&lt;存档名&gt;/refined.json</code>，原实时记录不会被覆盖。命令行手动下载模型也可使用 <code>python tools/download_offline_asr.py</code>。

---

## 开发与构建

技术栈：Python 3.12 · FastAPI + WebSocket（`uvicorn`）· sherpa-onnx（流式 ASR + CAM++ 声纹）· soundcard（WASAPI 麦克风与环回）· 原生 HTML/CSS/JS 前端（零构建、无框架依赖）。

```bash
# 安装开发依赖并运行测试（所有测试均在临时目录隔离运行，不碰你的存档）
pip install -r requirements-dev.txt
pytest tests/test_unit.py -q      # 单元与回归测试（55 项）
python tests/e2e_ws.py            # 全链路 WebSocket + 真模型 E2E
python tests/test_browser.py      # 无头 Chrome 浏览器交互验收（需本机装有 Chrome 或 Edge）

# 构建「解压即用」便携压缩包到 dist/release/（需 Python 3.12，打包后自动做中文路径离线自检）
python tools/build_portable.py
```

- 模块结构、WebSocket 指令协议、状态机与 功能实现与测试对照表见 **[docs/开发指南.md](docs/开发指南.md)**。
- 发布到 GitHub（本机打包上传 Releases / 打 tag 自动打包）的完整步骤见 **[docs/发布指南.md](docs/发布指南.md)**。

---

## 许可证与致谢

本项目代码基于 **[MIT License](LICENSE)** 开源。

- 本项目引用的第三方模型、框架与素材各自遵循其原始许可证，详见 **[docs/THIRD_PARTY_NOTICES.md](docs/THIRD_PARTY_NOTICES.md)**（sherpa-onnx、Zipformer 模型、3D-Speaker CAM++ 模型均为 Apache-2.0；Oopz 监听页本地内嵌的 Agora Web SDK 版权归声网 Agora 所有，仅用于本机监听页，主界面完全不加载）。
- **致谢**：
  - 语音与声纹推理框架 [sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx)（k2-fsa）与 [3D-Speaker](https://github.com/modelscope/3D-Speaker)（阿里巴巴 DAMO 团队）；
  - Oopz 非官方网关与签名方案参考了社区开源项目 [Oopzbot](https://github.com/DawningW/Oopzbot)；
  - 界面布局与闲置「冰封湖」小动画参考了 Google AI Studio 公开前端实现的视觉与节奏参数，画布动画与全部业务代码均为本项目自写实现。
