---
name: gemini-media-understand
description: |
  用 Gemini 网页（用户的 Pro 会员，默认“日常帮助 · 4 Hydrogen”＋思考等级“中”）解读视频和音频的内容：
  Playwright 脚本驱动专用 Chrome 上传文件，原生读取画面与声音，输出带时间戳的内容解读报告——讲了什么、
  内容脉络、核心观点与关键信息、术语解释、评析与要点速记，可选附完整逐字稿，可在同一对话里追问。
  无需抽帧、无需 Whisper。
  Use when: (1) 用户发来视频想知道它讲了什么、要总结/解读/提炼要点，
  (2) 用户发来音频（播客、访谈、讲座、会议录音、语音、歌曲）要解读或整理，
  (3) 需要逐字稿/转写/会议纪要/待办，(4) 想快速定位某个话题出现在第几分钟，
  (5) 针对视频/音频内容提具体问题。
  触发词：看懂视频、这个视频讲了什么、总结视频、解读视频、听一下这段音频、音频讲了什么、
  播客总结、会议录音整理、转文字、逐字稿、第几分钟讲了什么。
---

# Gemini 视频 / 音频内容解读

一条命令把视频或音频交给 Gemini 网页，拿回一份**内容解读**报告：它讲了什么、
怎么展开的、有哪些观点和信息、哪些说法靠谱、哪些值得记住。

定位是"帮人理解内容"，不是拉片式的制作手法拆解（剪辑、转场、动效、配乐）。
用户明确问制作手法时，用 `--focus`、`--prompt` 或 `--followup` 指定即可。

默认走 **Gemini 网页**（用自己的会员额度）；本 skill 自带 `scripts/gemini_web.py`，**单独安装即可使用**，不依赖其他 skill。API 脚本 `scripts/media_analyze.py` 留作备用，见文末。

## 网页版（默认）

```bash
SKILL="<skill目录>/scripts"

python -X utf8 "$SKILL/gemini_web.py" --check                                             # 首次运行检查登录状态
python -X utf8 "$SKILL/gemini_web_analyze.py" "path/to/video.mp4"                         # 解读视频
python -X utf8 "$SKILL/gemini_web_analyze.py" podcast.mp3 --transcript                    # 附逐字稿
python -X utf8 "$SKILL/gemini_web_analyze.py" talk.mp4 --focus "嘉宾怎么看 X？"           # 带问题看
python -X utf8 "$SKILL/gemini_web_analyze.py" lecture.mp4 --type audio                    # 视频只听声音（先抽音轨）
python -X utf8 "$SKILL/gemini_web_analyze.py" ref.mp4 --prompt "…" --followup "追问1" --followup "追问2"   # 同一对话连问
python -X utf8 "$SKILL/gemini_web_analyze.py" "https://www.youtube.com/watch?v=xxx" -o report.md
```

| 参数 | 说明 |
|---|---|
| `media` | 本地视频／音频路径，或 YouTube 链接（链接写进提示词，不上传） |
| `-o` | 报告路径，默认 `<文件名>_解读.md`（与源文件同目录） |
| `--type` | `auto`（默认）/ `video` / `audio`；对视频传 `audio` 先用 ffmpeg 抽 128k 立体声 mp3 再传 |
| `--transcript` `--focus` `--prompt` `--prompt-file` | 与 API 版同一套解读模板（脚本直接引用 `media_analyze.build_prompt`） |
| `--followup` | 同一对话里依次追问，可多次；每次回答在报告里单列「追问」一节 |
| `--model` | 模式选择器首行文字，默认 `日常帮助`（4 Hydrogen） |
| `--think` | 思考等级 `低`/`中`/`高`，默认 `中` |
| `--timeout` | 每次回答最多等几秒，默认 900 |

最后一行打印 JSON：`{"ok":true,"output":"…md","chat":"对话网址","answers":N,"chars":N}`；
失败时 `ok:false`，带 `error`、`chat` 和失败截图路径。

**要点**
- **不要用 4 Neon（更深入的分析）**：网页版的 Neon 看视频、听音频一律回“我只是一个语言模型…”（2026-12-03 实测，思考低／中都拒）。Hydrogen 和“自动”能看懂；4 Carbon 对 Pro 账号上锁。
- 模式和思考等级是账号全局记住的，别的脚本会改，所以本脚本每次都显式设置。
- 附件上传后要转圈处理（60 秒视频约 30 秒），处理完卡片才显示时长；没等完就发问，Gemini 当作没附件。脚本会等。
- 专用 Chrome、登录态和跨会话排队锁均由自带的 `scripts/gemini_web.py` 管理（锁文件 `~/.gemini-web/chrome.lock`）；如同时装了其他 Gemini 网页版 skill 会自动排队，最多等 30 分钟。详细排错见 [references/浏览器与排错.md](references/浏览器与排错.md)。
- 未登录时报 `NOT_LOGGED_IN`：请用户在弹出的专用 Chrome 里登录 Google 后重跑。
- 实测（60 秒 8 MB 成片）：解读模板约 36 秒、2600 字，画面文字与原画面一致；追问约 25 秒。模型报的时间点和乐器名仍可能不准。
- 每次运行在用户的 Gemini 历史里留一条对话。

## 分析与汇报

跑完后不要只告诉用户"报告写好了"。必须：

1. 读一遍生成的 markdown（报告路径看最后一行 JSON 的 output）；
2. 在回复里直接告诉用户：这段内容讲了什么、核心观点是什么、有哪些值得注意的信息或可疑说法，
   而不是让用户自己去看全文；
3. 用户带着问题来的（"他怎么看 X"、"第几分钟讲了 Y"），优先直接回答问题并给出时间点；
4. 附上报告文件路径。


## 为什么用 Gemini 而不是本地转写

| 能力 | 本地 ffmpeg + Whisper | Gemini |
|---|---|---|
| 口播 / 对话转写 | ✅ | ✅ |
| 画面里的文字、图表、演示内容 | ❌ | ✅ |
| 区分说话人、理解语气 | 弱 | ✅ |
| 直接给出结构化解读与评析 | ❌ 还要再喂给 LLM | ✅ 一步到位 |
| 隐私（文件不出本机） | ✅ | ❌ 需上传到云端 |


## 内置报告结构

视频与音频各有一套模板，结构一致：
一句话概括 → 基本信息（类型、时长、讲述者/说话人、受众）→ 内容脉络（按话题分段，带时间戳）
→ 核心观点与关键信息（带时间戳；视频含画面文字/图表，音频注明是谁的观点）
→ 概念与术语解释 → 评析（论证、依据、争议、立场）→ 要点速记（会议录音则为决定事项与待办）。
音频若主要是音乐，改为解读曲风、情绪、编曲与歌词主题。


---

# 备用：API 脚本 media_analyze.py

网页不可用（未登录、页面改版、排队太久）时再用。

## 前置条件（API）

环境变量 `GEMINI_API_KEY`（也接受 `GOOGLE_API_KEY`）必须存在。
若不存在，停止执行并让用户去 https://aistudio.google.com/apikey 创建，然后：

```bash
export GEMINI_API_KEY="<key>"   # Windows: setx GEMINI_API_KEY "<key>"（重开终端生效）
```

依赖：`requests`（不依赖 google-genai SDK）；m4a / wma / amr / opus 等格式需要 `ffmpeg` 转码。

**网络**：需要能访问 `generativelanguage.googleapis.com`。脚本默认自动探测本地常见代理端口（`127.0.0.1:7897`），不通时可用 `--proxy` 显式指定或 `--proxy none` 强制直连。


## 命令（API）

```bash
SKILL="<skill目录>/scripts"

# 解读视频（按扩展名自动识别类型）
python -X utf8 "$SKILL/media_analyze.py" "path/to/video.mp4" -q

# 解读音频（播客 / 讲座 / 会议录音 / 歌曲）
python -X utf8 "$SKILL/media_analyze.py" "path/to/podcast.mp3" -q

# 附完整逐字稿（带时间戳、分说话人，非中文附翻译）
python -X utf8 "$SKILL/media_analyze.py" meeting.m4a --transcript -q

# 带着具体问题去看/听（报告开头单独回答）
python -X utf8 "$SKILL/media_analyze.py" talk.mp4 --focus "嘉宾对 AI 取代程序员持什么态度？" -q

# 视频只关心声音内容（自动用 ffmpeg 抽出音轨，省 token）
python -X utf8 "$SKILL/media_analyze.py" lecture.mp4 --type audio -q

# YouTube 链接 / 指定输出路径 / 完全自定义 prompt
python -X utf8 "$SKILL/media_analyze.py" "https://www.youtube.com/watch?v=xxx" -o report.md -q
python -X utf8 "$SKILL/media_analyze.py" video.mp4 --prompt "列出视频里出现的所有书名和作者" -q
```


## 参数（API）

| 参数 | 说明 |
|---|---|
| `media` | 本地路径 / http(s) 直链 / YouTube URL（位置参数，必填） |
| `-o, --output` | 报告路径，默认 `<文件名>_解读.md`（与源文件同目录） |
| `-m, --model` | 默认 `gemini-3.8-flash` |
| `--type` | `auto`（默认，按扩展名）/ `video` / `audio`；对视频传 `audio` 只解读声音 |
| `--fps` | 视频采样帧率，默认 1.0，最高 24；音频忽略 |
| `--transcript` | 报告末尾附完整逐字稿 |
| `--focus` | 额外关心的问题，报告开头单独回答 |
| `--prompt` | 完全替换内置解读模板 |
| `--proxy` | 代理，默认自动探测 `127.0.0.1:7897`；`none` 强制直连 |
| `-q, --quiet` | 不把正文实时打到终端，只写文件（被 agent 调用时推荐） |

**支持格式**
- 视频：mp4 / mov / avi / mkv / webm / flv / wmv / mpeg / 3gp / m4v
- 音频（原生）：mp3 / wav / aac / flac / ogg / aiff
- 音频（自动转 mp3）：m4a / m4b / wma / amr / opus / ape / caf / mka


## 模型选择（API）

| 模型 | 适用 | 备注 |
|---|---|---|
| `gemini-3.8-flash` | **默认**，理解与总结质量最好 | 免费层可用，RPD 较低 |
| `gemini-3.5-flash-lite` | 批量跑、只要大意 | 免费层可用，便宜，细节弱 |
| `gemini-3.1-flash-lite` | 同上，更省 | 免费层可用 |
| `gemini-4-argon` / `gemini-3.1-pro-preview` | 极难的长内容 | **免费层不提供**，按 token 计费 |

成本参考：视频按 1 帧/秒 ≈ 258 token/帧，音频 ≈ 32 token/秒。
10 分钟视频 ≈ 15.5 万 prompt token；10 分钟纯音频 ≈ 1.9 万 token，所以只关心讲话内容时用
`--type audio` 能省很多。长内容加 `--transcript` 可能触发输出上限被截断，脚本会提示。
免费层配额按项目算（不是按 key），具体 RPM/TPM/RPD 只在 AI Studio 的 API key 页面显示。


## 关键协议细节（改代码前必读）

1. **本地文件必须走 Files API**：`upload/v1beta/files` 可恢复上传（先 `start` 拿 `x-goog-upload-url`，
   再 `upload, finalize` 送字节），上限 2GB。
2. **上传后 state 先是 `PROCESSING`**，必须轮询 `GET /v1beta/{file.name}` 到 `ACTIVE` 才可调用；
   脚本轮询上限 900s。
3. **`file.uri` 有效期 48 小时**。脚本用完即 `DELETE`，避免云端堆积。
4. **视频采样率写在 part 的 `video_metadata.fps`**（0 < fps ≤ 24），不是顶层参数；音频 part 不能带它。
5. **音频 MIME 只认官方列表**（wav/mp3/aiff/aac/ogg/flac），其他格式脚本先用 ffmpeg 转 mp3（单声道 64k）。
6. **鉴权用 `x-goog-api-key` 头**，不要拼 `?key=`（日志和代理里容易泄露）。
7. **流式用 `:streamGenerateContent?alt=sse`**，逐行解析 `data:` JSON；`usageMetadata` 在末尾。
8. **不要用 `requests` 的 env 代理继承**：某些环境自带的 `HTTPS_PROXY` 对 Google 会直接 SSL EOF。脚本里 `trust_env = False` + 显式 `proxies`，不要改掉。
9. **免费层的内容会被用于改进 Google 产品**。客户素材、未公开录音、私人会议建议走付费 key，并提醒用户。
10. **SSE 必须按字节读再手解 UTF-8**。Gemini 不声明 charset，`iter_lines(decode_unicode=True)`
    会退到 ISO-8859-1，中文全变乱码。
11. **503 是常态不是故障**。新模型高峰期经常 `UNAVAILABLE`，脚本已内置 5 次线性退避重试；429 也走同一套。
    高峰期还会出现"连接成功但流卡住不出字"，脚本把 SSE 静默超过 240s 视为卡死并重试。
    默认模型一直过载时，改用 `-m gemini-3.5-flash-lite`。
12. **新 key 可能是 `AQ.` 开头**（AI Studio 新签发的 Auth key），不是 `AIza`。这属正常。


## 参考

- 视频理解：https://ai.google.dev/gemini-api/docs/video-understanding
- 音频理解：https://ai.google.dev/gemini-api/docs/audio
- Files API：https://ai.google.dev/gemini-api/docs/files
- 速率限制：https://ai.google.dev/gemini-api/docs/rate-limits
- 定价：https://ai.google.dev/gemini-api/docs/pricing
