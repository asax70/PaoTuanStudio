# 第三方模型、代码与素材声明

跑团Studio 项目自身代码遵循 **MIT License**（见仓库根目录 [LICENSE](../LICENSE) 文件）。项目中引用或分发的第三方组件、模型权重与测试素材各自遵循其原始许可证，特此声明如下。

## 1. sherpa-onnx（推理框架）

- 项目地址：https://github.com/k2-fsa/sherpa-onnx
- 作者：k2-fsa 团队与贡献者
- 许可证：**Apache License 2.0**
- 用途：端上流式 Zipformer 语音识别（`OnlineRecognizer`）与说话人声纹嵌入提取（`SpeakerEmbeddingExtractor`）。

## 2. 流式语音识别模型

- 模型名称：`sherpa-onnx-streaming-zipformer-bilingual-zh-en-2023-02-20`（中英双语，int8 量化）
- 发布方：csukuangfj / k2-fsa（ModelScope 镜像 `pkufool`）
- 许可证：**Apache License 2.0**
- 本地存放于 `models/`（不纳入 Git 仓库，首次启动时自动下载或在界面点击下载，并逐文件校验 SHA-256）：

| 文件 | 大小（字节） | SHA-256 |
| --- | ---: | --- |
| `encoder-epoch-99-avg-1.int8.onnx` | 181,895,032 | `8fa764187a261844f859d7143ebaa563af5d10adfece4c18a8f414c88cba2a9b` |
| `decoder-epoch-99-avg-1.int8.onnx` | 13,091,040 | `1a70c593d71e53f023f5f55b0b4cfff5055abb786ee3992e5f63dc2e273cc4fa` |
| `joiner-epoch-99-avg-1.int8.onnx` | 3,228,404 | `1ed689c5ed19dbaa725d9d191bb4822b5f4855a39e1ffd28cbc1f340d25b2ee0` |
| `tokens.txt` | 56,317 | `a8e0e4ec53810e433789b54a5c0134a7eaa2ffca595a6334d54c00da858841d3` |

## 3. 声纹模型 CAM++（3D-Speaker）

- 原始模型：`iic/speech_campplus_sv_zh_en_16k-common_advanced`（3D-Speaker 中英双语说话人确认模型）
- 原始项目：https://github.com/modelscope/3D-Speaker
- 许可证：**Apache License 2.0**
- ONNX 导出分发：k2-fsa/sherpa-onnx 官方 GitHub Release（上游原有 tag 拼写 `speaker-recongition-models`）中的资产 `3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx`。权重未做任何修改，原样保存为本地文件名 `campplus_zh_en_16k_advanced.onnx`。
- 校验参数：大小 `28,281,165` 字节，SHA-256 `53cab20ba8f2eb2f6e2d89ecc18e88ef3222169b61b4419cbc13666744a4574b`。

## 4. 内置示例与测试音频

- **示例二（`assets/demo_bilingual_human.wav`）与测试切片（`tests/fixtures/0.wav`–`3.wav`）**：源自 sherpa-onnx 官方仓库测试音频（Apache License 2.0），用于验证中英混说识别与双人声纹区分。这些内置示例音频文件本身只读、不会被修改；进行录音记录时，程序默认把采集到的音频流另存为 `sessions/recordings/` 下的新 WAV 文件（可在录制设置中关闭原录音保存）。
- **示例一（`assets/demo_trpg.wav`）**：由 `tools/build_demo_audio.py` 调用 Windows 本机 SAPI5 语音（Microsoft Huihui Desktop 中文女声与 Microsoft Zira Desktop 英文女声）离线合成，作为内置跑团情景试播素材，无第三方录音版权问题。

## 5. Agora Web SDK（仅 Oopz 监听页使用）

- 文件路径：`tablelog/static/vendor/AgoraRTC_N-production.js`（版本 4.23.4）
- 来源：npm 包 `agora-rtc-sdk-ng`（https://www.npmjs.com/package/agora-rtc-sdk-ng）
- 版权与许可：Copyright © Agora, Inc. 保留所有权利，遵循声网 Agora SDK 许可协议（仅在用户主动使用 Oopz 按人分路功能并由无头浏览器加载本地监听页时执行，不连接任何第三方 CDN）。
