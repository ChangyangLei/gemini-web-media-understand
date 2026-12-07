# gemini-web-media-understand

一个可**独立安装使用**的 Agent Skill（Claude Code / Codex / Antigravity 等可用）：用 **Gemini 网页版**和你自己的会员额度（Pro / Ultra）**解读视频和音频的内容**。

通过 Playwright 驱动本机专用 Chrome 自动上传音视频文件、等待处理、提问并拿回结构化中文解读报告；Agent 只需读取最后一行 JSON，不截图、不读页面，省 Token，且无需抽帧、无需 Whisper。

## 它能输出什么

把视频、音频或 YouTube 链接交给 Gemini 网页版，输出带时间戳的 Markdown 解读报告：

- **一句话概括** & 基本信息（类型、时长、讲述者/说话人、目标受众）
- **内容脉络**：按话题分段，附时间点
- **核心观点与关键信息**：视频会提取画面里的文字、图表、数据；音频会注明是谁的观点
- **概念与术语解释**
- **评析**：论证是否充分、哪些有依据、哪些可能有争议、讲述者立场
- **要点速记**（会议录音则整理决定事项与待办）
- **可选**：完整逐字稿（`--transcript`，分说话人，外语附中文翻译）
- **可选**：同一对话连续追问（`--followup`，结果自动追加到报告中）

同时保留了 API 版脚本 `scripts/media_analyze.py` 作为备用（网页不可用时可切换到 `GEMINI_API_KEY`）。

## 为什么不用浏览器工具让 Agent 直接点

让 Agent 自己截图、读 DOM 再一步步点击，每次交互都要消耗大量 token。这里由 `scripts/gemini_web_analyze.py`（配合自带的 `scripts/gemini_web.py`）一次性完成打开页面、选模式与思考等级、上传附件、等待转圈处理完毕、发送提示词、等待生成并转为 Markdown 的全部流程。Agent 只读最后一行 JSON：

```json
{"ok": true, "output": "video_解读.md", "chat": "https://gemini.google.com/app/…", "answers": 1, "chars": 2610}
```

## 安装

将整个仓库克隆到你的 skills 目录即可（完全独立，不依赖其他 skill）：

```bash
git clone https://github.com/ChangyangLei/gemini-web-media-understand ~/.claude/skills/gemini-media-understand
pip install playwright   # 只用来通过 CDP 连接本机 Chrome，不需要执行 playwright install
```

其他依赖：
- **Google Chrome**（本机已安装即可）
- **ffmpeg**（可选，仅在对视频执行 `--type audio` 抽音轨或 API 备用模式下转码特殊音频格式时需要）
- **requests**（可选，仅在使用 API 备用脚本 `scripts/media_analyze.py` 时需要）

## 快速开始

### 1. 首次运行检查登录态

```bash
python -X utf8 scripts/gemini_web.py --check
```

若输出 `NOT_LOGGED_IN`，请在弹出的专用 Chrome 窗口中手动登录你的 Google 账号（登录态会持久保存在 `~/.video-publish/chrome-profile`，之后无需重复登录）。

### 2. 解读视频或音频

```bash
# 解读本地视频（默认输出 <文件名>_解读.md）
python -X utf8 scripts/gemini_web_analyze.py path/to/video.mp4

# 解读播客 / 会议录音并附完整逐字稿
python -X utf8 scripts/gemini_web_analyze.py podcast.mp3 --transcript

# 带着具体问题去看 / 听
python -X utf8 scripts/gemini_web_analyze.py talk.mp4 --focus "嘉宾怎么看待 X？"

# 视频只听声音（自动用 ffmpeg 抽 128k 立体声 mp3 再上传）
python -X utf8 scripts/gemini_web_analyze.py lecture.mp4 --type audio

# 同一对话里连续追问
python -X utf8 scripts/gemini_web_analyze.py ref.mp4 --prompt "拆解这段视频的叙事结构" --followup "配乐和音效怎么配合的？"

# 解读 YouTube 链接并指定输出路径
python -X utf8 scripts/gemini_web_analyze.py "https://www.youtube.com/watch?v=xxx" -o report.md
```

## 常用参数

| 参数 | 说明 |
|---|---|
| `media` | 本地视频／音频路径，或 YouTube 链接 |
| `-o, --output` | 输出 Markdown 路径，默认 `<文件名>_解读.md` |
| `--type` | `auto`（默认）/ `video` / `audio`；对视频传 `audio` 会先抽音轨 |
| `--transcript` | 报告末尾附完整逐字稿 |
| `--focus` | 额外关心的问题，报告开头单独回答 |
| `--prompt` / `--prompt-file` | 完全替换内置解读模板 |
| `--followup` | 同一对话内依次追问（可传多次） |
| `--model` | 模式选择器首行文字，默认 `日常帮助`（4 Hydrogen） |
| `--think` | 思考等级 `低` / `中` / `高`，默认 `中` |
| `--timeout` | 每次回答最多等待秒数，默认 `900` |

## 注意事项

- **不要选 4 Neon（更深入的分析）**：实测网页版 Neon 对上传的视频和音频会拒绝读取（回复“我只是一个语言模型”）。脚本默认显式切到“日常帮助”（4 Hydrogen）＋思考等级“中”。
- **跨会话排队锁**：与同系列 Gemini 网页版 skill 共用 `~/.gemini-web/chrome.lock` 锁文件，同一时间只跑一个任务，不会互相抢页面。
- **更多排错说明**：见 [references/浏览器与排错.md](references/浏览器与排错.md)。
- **API 备用模式**：详见 [SKILL.md](SKILL.md) 后半部分。

## License

MIT
