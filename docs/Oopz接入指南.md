# Oopz 语音房接入指南（按平台身份分人归属）

跑团Studio的 Oopz 监听桥让“谁在说话”不再靠猜测：它以**监听端**身份进入你的 Oopz 语音频道，向底层声网（Agora）RTC 频道订阅**每位成员各自的独立音轨**，把每个人放进工作台「声音来源」里的独立虚拟来源中。

> ⚠️ **重要声明（使用前必读）**
> - Oopz 网关与签名协议来自社区公开的非官方逆向方案（参考 [Oopzbot](https://github.com/DawningW/Oopzbot)），**不属于 Oopz 官方公开 API**。Oopz 官方更新接口、签名算法或风控策略后，本功能可能失效。
> - 监听端使用的是**你自己的 Oopz 账号**进入频道。一个 Oopz 账号同一时刻只能待在一个语音频道里：如果你随后在 Oopz 客户端里手动切去了别的频道，本监听桥会被顶下线（断开后重新连接即可恢复）。
> - 请仅用于你自己参与的跑团/语音房转写，尊重其他成员隐私与平台规则，不要做无人值守的大规模录音或抓取。
> - 你的私钥与 JWT 属于账号凭据，只保存在本机 `oopz_credentials.json`（已加入 `.gitignore`），请妥善保管，不要外发或提交到任何代码仓库。

## 1. 工作原理

```text
跑团Studio后端 (Python)
   │  ① RSA 签名 REST 请求 → https://gateway.oopz.cn
   │     POST /client/v1/area/v1/enter                  （进入域）
   │     POST /area/v2/channel/enter                    （进入语音频道，拿 roomId + Agora Token）
   │     POST /area/v3/channel/membersByChannels        （每 4 秒拉取在线成员 UID 列表）
   │     POST /client/v1/person/v1/personInfos          （批量拉取成员昵称并缓存）
   ▼
本机 Chrome / Edge（--headless=new，后台静默运行，无外放声音）
   │  ② 打开本地页面 http://127.0.0.1:<端口>/oopz-listener
   │     加载本地 vendor/AgoraRTC_N-production.js（不走 CDN）
   │  ③ client.join(appId, roomId, token) → user-published → subscribe(user, "audio")
   │     每个成员的音轨进入独立 MediaStreamSource → AudioWorklet 重采样到 16kHz → 20ms PCM16
   ▼
本地 WebSocket /ws/oopz（Base64 PCM 回传） → OopzBridge 按用户 UID 放入独立队列
   │
   ├─ 选「Oopz · 某人」：只录这一个人的队列，段落发言人自动标记为该成员的 Oopz 昵称（平台身份，零误差）
   └─ 选「Oopz · 全员混音（配合声纹归属）」：把各成员音轨混成一路转写，再用 CAM++ 声纹自动分人
```

## 2. 第一步：获取你自己的凭据（4 个字段）

1. 用 Chrome 或 Edge 打开 <https://web.oopz.cn> 并正常登录。
2. 按 `F12` 打开开发者工具，切到 **Console（控制台）** 标签。
3. 把项目文件 [`docs/oopz_extract.js`](oopz_extract.js) 的**全部内容**复制粘贴进 Console，回车执行。
4. 页面会输出一个 JSON 凭据骨架（含 `person_uid`、`jwt_token`、`device_id` 等字段）。**保持这个网页打开不要关**，然后在 Oopz 网页里随便发一条消息（比如给好友发个“1”），脚本拦截到一次请求签名后会自动捕获 RSA 私钥并重新输出完整 JSON（`private_key` 不再是空字符串）。
5. 复制最终完整的 JSON。

> 小提示：如果浏览器 Console 提示不允许粘贴，按提示手动输入 `allow pasting` 回车后再粘贴一次即可。

## 3. 第二步：把凭据保存到本机（两种方式任选）

### 方式 A：在工作台界面里直接填写（推荐）

1. 打开跑团Studio工作台，右侧「录制」标签往下找到 **Oopz 语音房监听（按人分路）** 卡片。
2. 点击 **「填写 / 更新 Oopz 凭据 →」**。
3. 把 `oopz_extract.js` 输出的字段逐项填入（`private_key` 支持直接粘贴 JSON 里的 PEM 字符串，也支持粘贴去掉了换行的 base64 字符串，程序会自动包上 PEM 头尾）。
4. 点「保存到本机」，内容会写入项目根目录的 `oopz_credentials.json`。

### 方式 B：手动新建 JSON 文件

在项目根目录（和 `run.py` 同级）创建 `oopz_credentials.json`：

```json
{
  "person_uid": "你的用户UID",
  "jwt_token": "你的登录态签名",
  "device_id": "你的设备ID",
  "private_key": "-----BEGIN PRIVATE KEY-----\nMIGHAoGBAM...\n-----END PRIVATE KEY-----\n",
  "agora_app_id": "358eebceadb94c2a9fd91ecd7b341602"
}
```

`agora_app_id` 已默认预填 Oopz 公开的声网应用 ID（社区公开值），如果平台换了值导致加入频道时报 `invalid vendor key` / `app id`，从浏览器网络面板里 `channel/enter` 响应或 Agora 请求里的 appId 复制下来覆盖即可。

## 4. 第三步：找到域 ID 和频道 ID 并连接

进入 Oopz 网页版，点进你要跑团的域（服务器）并进入语音频道，看浏览器地址栏，例如：

`https://web.oopz.cn/#/.../area/123456789/channel/987654321`

- 域 ID（`area`）：`123456789`
- 语音频道 ID（`channel`）：`987654321`（必须是**语音频道**；文字频道进去会报「未返回 Agora Token」）

在工作台右侧 **录制 → Oopz 语音房监听** 里填入这两个数字，点 **「连接监听」**。首次连接浏览器内核启动大约需要 3–10 秒。

连接成功后：
- **在线成员来源**：「声音来源」下拉和底部胶囊菜单里会多出 `Oopz · 昵称` 列表（按你 Oopz 账号看到的昵称显示），以及 `Oopz · 全员混音（配合声纹归属）`。
- **只录某人（平台身份归属）**：选 `Oopz · 阿杰`，点「开始记录」。只有阿杰说话会被转写，落下来的段落默认发言人就是「阿杰」（平台身份直接决定，不受混音或相似度误判影响）。
- **全员混音 + 声纹归属**：选 `Oopz · 全员混音`，先用 Oopz 单人源给每个人注册声纹（或直接点 Oopz 成员列表里 TA 名字旁的 **「录声纹」** 一键采 6 秒独立音轨注册到昵称名下，不用先录段落），之后录全场混音，由声纹自动把段落分给不同的人。
- **机主自己也开麦说话（线上玩家模式）**：桥会把监听账号自身的 Agora 上行音轨滤掉，避免把你自己客户端发出的声音再收一遍——因此纯混音会漏掉你自己的台词。解决办法是在「录制」页开启 **「同时混入我的麦克风」**（选你的本机麦克风，建议戴耳机防外放被麦克风重复收进去）：远端队友声音与你的麦克风声音会合流进同一条转写，并在「标注 → 现场录声纹」里**选你的麦克风、名字填你的昵称**给自己也录一份声纹，开启「声纹自动识别人」即可把你和队友一起自动分人。机主只听不说时把该开关关掉即可。
- 声纹名字 = 对方 Oopz 昵称时，混音声纹归属标出的名字就是平台昵称（底层仍靠声纹相似度匹配，多人重叠说话或音色极像时仍需人工校对兜底）。
- **成员实时变动**：每 4 秒同步一次频道在线列表和昵称，同时监听 Agora 的 `user-joined` / `user-left` 事件即时增删来源。中途有人进房，几秒之内（发布音轨时立即）就会出现在来源里。
- **Token 自动续期**：
  - Agora 触发 `token-privilege-will-expire` 或 `token-privilege-did-expire` 事件时，桥会自动向 Oopz 网关重新进频道拿新 Token，并在监听页调用 `client.renewToken(newToken)` **热更新 Token，不中断当前音频流**；
  - 另有每 40 分钟一次的主动兜底刷新；拉取失败会在 Oopz 卡片里显示具体错误，可在停止后重连恢复。

点 **「断开」**（或关闭整个程序）会退出 Agora 频道、向 Oopz 网关发送离开语音频道请求并结束后台 Chrome 进程。

## 5. 常见问题排查

| 现象 / 报错 | 原因与处理方法 |
|---|---|
| `尚未配置 Oopz 凭据` / `凭据缺少字段` | 检查 `oopz_credentials.json` 是否放在项目根目录、4 个字段是否齐全、`person_uid` 是否为字符串数字 |
| `RSA 私钥格式无效（需 PKCS#8 PEM）` | 私钥没抓全或复制时丢了换行；用界面「填写凭据」重新粘贴完整 base64 或 PEM，程序会自动排版 |
| `Oopz 接口 ... HTTP 401 / 403` 或 `Oopz-Signature` 相关错误 | `jwt_token`（登录签名）过期了。回 `web.oopz.cn` 刷新登录，重新运行 `oopz_extract.js` 提取最新 JSON 更新 |
| `Agora 监听页连接超时` | 本机 Chrome/Edge 启动受限或被安全软件拦截。确认 `C:\Program Files\Google\Chrome\Application\chrome.exe` 或 Edge 存在；若企业策略限制 `--user-data-dir`，把 `TABLELOG_CACHE_DIR` 指到有写权限的目录 |
| `join-failed: invalid vendor key / app id` | Oopz 换了声网 AppID。在凭据里更新 `agora_app_id`（见第 3 节说明） |
| 能看到成员但转写没字 / 8 秒后提示「几乎听不到声音」 | 对方正在静音（麦克风未发布音频），或对方还没说话；可在 Oopz 网页确认对方语音状态正常 |
| 成员来源名显示为「成员xxxx」而非平台昵称 | 成员事件（`user-joined`）和首次收到音频时都会尝试把声网数字 UID 与 Oopz 用户 ID 关联并补齐已拉到的平台昵称；仍显示尾号说明昵称映射规则未命中，来源音轨本身仍按独立成员区分。默认对应规则为 Oopz UID 前 9 位或 `% 2^32`（见 `bridge.py` 的 `_lookup_oopz_uid`），如平台规则不同可在此补充映射 |
| 监听中途突然全部没声 | 你的 Oopz 桌面客户端切到了别的语音频道，把监听身份挤掉了。停止监听后重连，并保持你自己的客户端停留在被监听的频道（或只用监听桥、不开客户端同号进房） |
| 不想暴露公网 IP 或浏览器调试端口 | 监听页只在本机回环 `127.0.0.1` 通信；调试端口仅在连接期间随机分配，停止即关闭 |

## 6. 与本地转写管线如何配合

Oopz 监听桥本身**不做任何识别**：它只把每个成员的声音以 16 kHz / 20 ms PCM16 帧送进跑团Studio同一个流式 ASR 与声纹管线。因此断句、校对、标签、存档、导出与声纹库全都复用同一套能力，选定 `Oopz · 某人` 后在录制中同样受「来源锁定」保护（换人或换混音需先停止再切换）。
