# -*- coding: utf-8 -*-
"""media_analyze.py — 用 Gemini 解读视频 / 音频的内容

用法:
    python media_analyze.py <视频或音频路径/URL> [-o 输出.md] [-m 模型名] [--type auto|video|audio]
                            [--fps 1.0] [--transcript] [--focus 关注点] [--prompt 自定义]

环境变量:
    GEMINI_API_KEY      必填（Google AI Studio 的 API Key；也接受 GOOGLE_API_KEY）
    GEMINI_MODEL        可选，默认 gemini-3.8-flash
    GEMINI_PROXY        可选，显式代理，如 http://127.0.0.1:7897

要点（Gemini Developer API / v1beta 原生 REST，无第三方 SDK 依赖）:
    - 本地文件先走 Files API 可恢复上传（≤2GB），轮询到 state=ACTIVE 才能用
    - 上传返回的 file.uri 有效期 48 小时，用完即删（脚本会自动 DELETE）
    - 视频采样由 videoMetadata.fps 控制（0 < fps <= 24，默认 1 帧/秒）；音频不传 fps
    - Gemini 原生不支持的音频格式（m4a/wma/amr/opus 等）会用 ffmpeg 转成 mp3 再上传
    - 必须显式传 proxies，否则会被系统里的 broken proxy 环境变量劫持
"""
import argparse
import mimetypes
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import urlparse

# Windows 控制台默认 GBK，中文进度会乱码或抛 UnicodeEncodeError
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

DEFAULT_BASE_URL = "https://generativelanguage.googleapis.com"
DEFAULT_MODEL = "gemini-3.8-flash"
DEFAULT_FPS = 1.0
DEFAULT_PROXY = "http://127.0.0.1:7897"          # Clash Verge 默认混合端口
API_VERSION = "v1beta"
POLL_TIMEOUT = 900                               # 等待文件转 ACTIVE 的上限（秒）
RETRY_ATTEMPTS = 5                               # 503/429 过载重试次数
RETRY_BACKOFF = 8                                # 退避基数（秒），线性递增
STREAM_STALL_TIMEOUT = 240                       # 流式输出静默超过此秒数视为卡死并重试
YOUTUBE_HOSTS = ("youtube.com", "youtu.be")

# Gemini 原生接受的音频 MIME（官方列表）
AUDIO_NATIVE = {
    ".wav": "audio/wav", ".mp3": "audio/mp3", ".aiff": "audio/aiff", ".aif": "audio/aiff",
    ".aac": "audio/aac", ".ogg": "audio/ogg", ".flac": "audio/flac",
}
# 常见但需先转码的音频格式
AUDIO_CONVERT = {".m4a", ".wma", ".amr", ".opus", ".ape", ".caf", ".mka", ".m4b"}
VIDEO_MIME = {
    ".mp4": "video/mp4", ".mpeg": "video/mpeg", ".mpg": "video/mpg", ".mov": "video/mov",
    ".avi": "video/avi", ".flv": "video/x-flv", ".webm": "video/webm", ".wmv": "video/wmv",
    ".3gp": "video/3gpp", ".mkv": "video/x-matroska", ".m4v": "video/mp4",
}


# ---------------------------------------------------------------- Prompt

VIDEO_PROMPT = """你是一名认真、客观的内容解读者。请完整观看这段视频（画面里的文字、图表、演示，以及音轨里的讲话都要理解），帮我弄懂它**讲了什么**。重点是内容本身，不要分析剪辑、转场、动效、配乐这类制作手法，除非它们直接影响内容的理解。

## 一、一句话概括
这段视频的主题是什么，核心结论/主张是什么。

## 二、基本信息
- 类型：（如 知识科普 / 新闻报道 / 访谈 / 课程讲解 / 产品评测 / Vlog / 演讲 / 纪录片 …）
- 时长：
- 出场人物/讲述者：（能识别的身份、立场；无法确认就写"未说明"）
- 面向的受众：

## 三、内容脉络
按内容逻辑（而不是按镜头）分成若干部分，每部分：
- **[MM:SS-MM:SS] 小标题**：这一部分讲了什么，用 2~4 句话说清楚。

## 四、核心观点与关键信息
逐条列出视频里的主要观点、论据、事实、数据、案例；画面中出现的重要文字/图表/数据也要提取出来。每条标注出现的时间点 [MM:SS]。

## 五、概念与术语解释
视频里出现的、普通观众可能不懂的专业概念或背景知识，逐个用通俗的话解释。没有则写"无"。

## 六、评析
- 论证是否充分、逻辑是否自洽；
- 哪些说法有明确依据，哪些是观点/推测/可能存在争议或夸大；
- 讲述者可能的立场或利益相关。

## 七、要点速记
3~5 条最值得记住的收获。

全部用中文回答（专有名词可保留原文），时间戳必须准确，不要编造视频里没有的内容。"""

AUDIO_PROMPT = """你是一名认真、客观的内容解读者。请完整听完这段音频，帮我弄懂它**讲了什么**。

## 一、一句话概括
这段音频的主题是什么，核心结论/主张是什么。

## 二、基本信息
- 类型：（如 播客 / 访谈 / 讲座课程 / 会议录音 / 有声书 / 新闻广播 / 电话录音 / 语音备忘 / 音乐 …）
- 时长：
- 说话人：共几位，各自的身份/角色（能从内容判断就写出依据；无法判断就用"说话人A/B"区分）
- 语言与口音、录音环境（简短即可）：

## 三、内容脉络
按话题切换分段，每段：
- **[MM:SS-MM:SS] 小标题**：谁在说、说了什么，用 2~4 句话说清楚。

## 四、核心观点与关键信息
逐条列出主要观点、论据、事实、数据、案例、结论；多人对话时注明是谁的观点，以及彼此的分歧或共识。每条标注时间点 [MM:SS]。

## 五、概念与术语解释
出现的专业概念、背景知识、人名/机构名，逐个用通俗的话解释。没有则写"无"。

## 六、评析
- 论证是否充分、逻辑是否自洽；
- 哪些说法有明确依据，哪些是观点/推测/可能存在争议或夸大；
- 语气与情绪（如果对理解内容有意义，比如明显的讽刺、犹豫、激动）。

## 七、待办与要点速记
如果是会议/讨论：列出决定事项、待办与负责人。否则：列出 3~5 条最值得记住的收获。

如果这段音频主要是音乐，请改为解读：曲风、情绪、编曲乐器、歌词大意与主题（不要逐句抄写歌词）。

全部用中文回答（专有名词可保留原文），时间戳必须准确，听不清的地方标注"[听不清]"，不要编造。"""

TRANSCRIPT_ADDON = """

## 附录：逐字稿
在报告最后附上完整逐字稿：按说话人分段，每段开头标注 [MM:SS] 和说话人；保留原语言，非中文内容在每段下方给出中文翻译；听不清处标 [听不清]。"""


def build_prompt(kind: str, custom: str | None, focus: str | None, transcript: bool) -> str:
    if custom:
        prompt = custom
    else:
        prompt = AUDIO_PROMPT if kind == "audio" else VIDEO_PROMPT
    if focus:
        prompt += f"\n\n另外，我特别关心的问题是：{focus}\n请在报告开头单独用一节「重点回答」直接回答它，并给出对应时间点。"
    if transcript:
        prompt += TRANSCRIPT_ADDON
    return prompt


# ---------------------------------------------------------------- 基础设置

def api_key() -> str:
    key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if not key:
        sys.exit("缺少 GEMINI_API_KEY 环境变量。到 https://aistudio.google.com/apikey 创建后 "
                 "执行: setx GEMINI_API_KEY \"<your-key>\"  然后重开终端。")
    return key


def resolve_proxy(arg: str | None) -> dict | None:
    """显式决定走不走代理；不使用 requests 继承的 env 代理（本机的 env 代理对 Google 不通）。"""
    if arg == "none":
        return None
    candidate = arg or os.environ.get("GEMINI_PROXY")
    if candidate:
        return {"http": candidate, "https": candidate}
    host, port = DEFAULT_PROXY.split("//", 1)[1].split(":")
    try:
        with socket.create_connection((host, int(port)), timeout=1.5):
            return {"http": DEFAULT_PROXY, "https": DEFAULT_PROXY}
    except OSError:
        return None


def is_url(value: str) -> bool:
    return value.startswith(("http://", "https://"))


def is_youtube(value: str) -> bool:
    return is_url(value) and any(h in value for h in YOUTUBE_HOSTS)


def detect_kind(name: str, mime_hint: str | None = None) -> str:
    """根据扩展名 / MIME 判断是 video 还是 audio。"""
    ext = Path(name).suffix.lower()
    if ext in AUDIO_NATIVE or ext in AUDIO_CONVERT:
        return "audio"
    if ext in VIDEO_MIME:
        return "video"
    mime = mime_hint or mimetypes.guess_type(name)[0] or ""
    if mime.startswith("audio/"):
        return "audio"
    return "video"


# ---------------------------------------------------------------- HTTP 层

def with_net_retry(what: str, fn):
    """网络层（SSL EOF / 连接重置 / 超时）失败时退避重试；HTTP 错误码不在这里处理。"""
    import requests
    for attempt in range(1, RETRY_ATTEMPTS + 1):
        try:
            return fn()
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
            if attempt == RETRY_ATTEMPTS:
                sys.exit(f"{what} 失败（网络错误，已重试 {RETRY_ATTEMPTS} 次）: {str(e)[:200]}\n"
                         f"→ 检查 Clash 是否开启、{DEFAULT_PROXY} 是否可用，或用 --proxy 指定。")
            wait = RETRY_BACKOFF * attempt
            print(f"[retry] {what}: {type(e).__name__}，{wait}s 后第 {attempt + 1} 次尝试",
                  file=sys.stderr, flush=True)
            time.sleep(wait)


def make_session(proxies: dict | None):
    import requests
    print(f"[net] 代理: {(proxies or {}).get('https') or '直连'}", file=sys.stderr, flush=True)
    s = requests.Session()
    s.proxies = proxies or {}          # 显式覆盖，避免 env 代理干扰
    s.trust_env = False
    return s


def explain(resp, what: str) -> None:
    body = resp.text[:600] if resp.text else ""
    hint = ""
    if resp.status_code == 429:
        hint = "\n→ 触发免费层配额（RPM/TPM/RPD），等一分钟或换 gemini-3.5-flash-lite。"
    elif resp.status_code in (401, 403):
        hint = "\n→ Key 无效、未启用 API，或该 Key 所在项目不支持此模型。"
    elif resp.status_code == 404:
        hint = "\n→ 模型名或文件不存在，检查 -m 参数与模型当前可用性。"
    elif resp.status_code == 400 and "mime" in body.lower():
        hint = "\n→ 文件格式不被接受，可先用 ffmpeg 转成 mp4（视频）或 mp3（音频）。"
    sys.exit(f"{what} 失败 (HTTP {resp.status_code}): {body}{hint}")


# ---------------------------------------------------------------- 本地文件准备

def mime_for(path: Path, kind: str) -> str:
    ext = path.suffix.lower()
    if kind == "audio" and ext in AUDIO_NATIVE:
        return AUDIO_NATIVE[ext]
    if kind == "video" and ext in VIDEO_MIME:
        return VIDEO_MIME[ext]
    return mimetypes.guess_type(path.name)[0] or ("audio/mp3" if kind == "audio" else "video/mp4")


def convert_audio(path: Path) -> Path:
    """把 Gemini 不原生支持的音频转成 mp3（单声道 64kbps，语音足够，体积小）。"""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        sys.exit(f"{path.suffix} 不是 Gemini 原生支持的音频格式，且未找到 ffmpeg。"
                 "请先安装 ffmpeg（winget install Gyan.FFmpeg）或手动转成 mp3/wav。")
    out = Path(tempfile.gettempdir()) / f"gemini_conv_{int(time.time())}.mp3"
    print(f"[media] 转码 {path.suffix} → mp3 …", file=sys.stderr, flush=True)
    r = subprocess.run([ffmpeg, "-y", "-loglevel", "error", "-i", str(path), "-vn",
                        "-ac", "1", "-b:a", "64k", str(out)], capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    if r.returncode != 0 or not out.is_file():
        sys.exit(f"ffmpeg 转码失败: {r.stderr[-500:]}")
    return out


# ---------------------------------------------------------------- Files API

def upload_file(session, key: str, path: Path, mime: str) -> dict:
    """可恢复上传：start 拿 upload_url，再一次 upload+finalize 送字节。"""
    size = path.stat().st_size
    print(f"[media] 上传中: {path.name} ({size/1e6:.1f} MB, {mime})", file=sys.stderr, flush=True)

    start = with_net_retry("发起上传", lambda: session.post(
        f"{DEFAULT_BASE_URL}/upload/{API_VERSION}/files",
        headers={
            "x-goog-api-key": key,
            "X-Goog-Upload-Protocol": "resumable",
            "X-Goog-Upload-Command": "start",
            "X-Goog-Upload-Header-Content-Length": str(size),
            "X-Goog-Upload-Header-Content-Type": mime,
            "Content-Type": "application/json",
        },
        json={"file": {"display_name": path.name}},
        timeout=120,
    ))
    if not start.ok:
        explain(start, "发起上传")
    upload_url = start.headers.get("x-goog-upload-url")
    if not upload_url:
        sys.exit("上传初始化未返回 x-goog-upload-url，响应头缺失。")

    def _send():
        with path.open("rb") as fh:          # 每次重试重新打开，从头发送
            return session.post(
                upload_url,
                headers={
                    "Content-Length": str(size),
                    "X-Goog-Upload-Offset": "0",
                    "X-Goog-Upload-Command": "upload, finalize",
                },
                data=fh,
                timeout=3600,
            )
    up = with_net_retry("上传文件", _send)
    if not up.ok:
        explain(up, "上传文件")
    info = up.json().get("file") or {}
    if not info.get("name"):
        sys.exit(f"上传返回异常: {up.text[:500]}")
    print(f"[media] 已上传: {info['name']}  state={info.get('state')}", file=sys.stderr, flush=True)
    return info


def wait_active(session, key: str, file_info: dict) -> dict:
    name = file_info["name"]
    deadline = time.time() + POLL_TIMEOUT
    state = file_info.get("state", "PROCESSING")
    while state == "PROCESSING":
        if time.time() > deadline:
            sys.exit(f"文件处理超时（>{POLL_TIMEOUT}s），文件可能过长或编码不受支持。")
        time.sleep(3)
        resp = with_net_retry("查询文件状态", lambda: session.get(
            f"{DEFAULT_BASE_URL}/{API_VERSION}/{name}", headers={"x-goog-api-key": key}, timeout=60))
        if not resp.ok:
            explain(resp, "查询文件状态")
        file_info = resp.json()
        state = file_info.get("state", "PROCESSING")
        print(f"[media] 处理中… state={state}", file=sys.stderr, flush=True)
    if state == "FAILED":
        sys.exit(f"Gemini 处理文件失败: {file_info}")
    return file_info


def delete_file(session, key: str, name: str) -> None:
    try:
        session.delete(f"{DEFAULT_BASE_URL}/{API_VERSION}/{name}",
                       headers={"x-goog-api-key": key}, timeout=30)
        print(f"[media] 已清理云端文件: {name}", file=sys.stderr)
    except Exception:
        pass


# ---------------------------------------------------------------- 生成

def build_parts(file_uri: str, mime: str, prompt: str, kind: str, fps: float) -> list:
    part = {"file_data": {"mime_type": mime, "file_uri": file_uri}}
    if kind == "video" and fps and fps > 0:
        part["video_metadata"] = {"fps": min(float(fps), 24.0)}
    return [part, {"text": prompt}]


def stream_generate(session, key: str, model: str, parts: list, quiet: bool = False) -> tuple[str, dict]:
    import json

    url = f"{DEFAULT_BASE_URL}/{API_VERSION}/models/{model}:streamGenerateContent?alt=sse"
    payload = {
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": {"temperature": 0.3, "maxOutputTokens": 65536},
    }
    import requests

    print(f"[call] model={model}", file=sys.stderr, flush=True)
    retryable = (429, 500, 502, 503, 504)
    for attempt in range(1, RETRY_ATTEMPTS + 1):
        last = attempt == RETRY_ATTEMPTS
        try:
            # 读超时 = 两个 SSE 块之间允许的最长静默；高峰期连接成功后流可能卡死不动
            resp = session.post(url, headers={"x-goog-api-key": key, "Content-Type": "application/json"},
                                json=payload, stream=True, timeout=(60, STREAM_STALL_TIMEOUT))
            if not resp.ok:
                if resp.status_code in retryable and not last:
                    reason = f"HTTP {resp.status_code}"
                    resp.close()
                    raise _Retry(reason)
                explain(resp, "调用模型")
            return _read_sse(resp, quiet)
        except (_Retry, requests.exceptions.ConnectionError, requests.exceptions.Timeout,
                requests.exceptions.ChunkedEncodingError) as e:
            if last:
                sys.exit(f"调用模型失败（重试 {RETRY_ATTEMPTS} 次）: {e}\n"
                         f"→ 模型高峰期过载，稍后再试或加 -m gemini-3.5-flash-lite。")
            wait = RETRY_BACKOFF * attempt
            print(f"\n[retry] {type(e).__name__}: {str(e)[:120]}，{wait}s 后第 {attempt + 1} 次尝试",
                  file=sys.stderr, flush=True)
            time.sleep(wait)


class _Retry(Exception):
    pass


def _read_sse(resp, quiet: bool) -> tuple[str, dict]:
    import json

    chunks, usage, finish = [], {}, None
    # 必须按字节读再自己解 UTF-8：Gemini SSE 不声明 charset，
    # requests 的 decode_unicode=True 会退到 ISO-8859-1，中文全变乱码。
    for raw in resp.iter_lines(decode_unicode=False):
        if not raw:
            continue
        line = raw.decode("utf-8", errors="replace")
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if not data or data == "[DONE]":
            continue
        try:
            obj = json.loads(data)
        except json.JSONDecodeError:
            continue
        if obj.get("usageMetadata"):
            usage = obj["usageMetadata"]
        if obj.get("promptFeedback", {}).get("blockReason"):
            sys.exit(f"请求被安全策略拦截: {obj['promptFeedback']['blockReason']}")
        for cand in obj.get("candidates") or []:
            finish = cand.get("finishReason") or finish
            for p in (cand.get("content") or {}).get("parts") or []:
                t = p.get("text")
                if t:
                    chunks.append(t)
                    if not quiet:
                        print(t, end="", file=sys.stderr, flush=True)
    text = "".join(chunks)
    if not text.strip():
        sys.exit(f"模型返回为空（finishReason={finish}）")
    if finish == "MAX_TOKENS":
        print("\n[warn] 输出达到上限被截断；长音视频加 --transcript 时容易出现，可去掉逐字稿或分段处理。",
              file=sys.stderr)
    return text, usage


# ---------------------------------------------------------------- 主流程

def download(session, url: str) -> tuple[Path, str | None]:
    suffix = Path(urlparse(url).path).suffix.lower() or ".bin"
    tmp = Path(tempfile.gettempdir()) / f"gemini_dl_{int(time.time())}{suffix}"
    print(f"[media] 下载远程文件: {url}", file=sys.stderr, flush=True)
    with session.get(url, stream=True, timeout=1800) as r:
        if not r.ok:
            explain(r, "下载文件")
        ctype = (r.headers.get("Content-Type") or "").split(";")[0].strip() or None
        with tmp.open("wb") as fh:
            for chunk in r.iter_content(1 << 20):
                fh.write(chunk)
    if suffix == ".bin" and ctype:
        ext = mimetypes.guess_extension(ctype) or ""
        if ext:
            new = tmp.with_suffix(ext)
            tmp.rename(new)
            tmp = new
    return tmp, ctype


def analyze(source: str, kind_arg: str, prompt_args: dict, model: str, fps: float,
            proxy: dict | None, quiet: bool = False) -> tuple[str, dict, str]:
    key = api_key()
    session = make_session(proxy)

    temps: list[Path] = []
    cloud_name = None
    try:
        if is_youtube(source):
            kind = "audio" if kind_arg == "audio" else "video"
            uri, mime = source, "video/*"
            print(f"[media] 直接用 YouTube URL: {source}", file=sys.stderr)
        else:
            ctype = None
            if is_url(source):
                local, ctype = download(session, source)
                temps.append(local)
            else:
                local = Path(source)
                if not local.is_file():
                    sys.exit(f"文件不存在: {source}")

            kind = kind_arg if kind_arg != "auto" else detect_kind(local.name, ctype)
            if kind == "audio" and local.suffix.lower() not in AUDIO_NATIVE:
                local = convert_audio(local)
                temps.append(local)
            mime = mime_for(local, kind)

            info = upload_file(session, key, local, mime)
            cloud_name = info["name"]
            info = wait_active(session, key, info)
            uri, mime = info["uri"], info.get("mimeType") or mime

        print(f"[media] 类型: {'音频' if kind == 'audio' else '视频'}", file=sys.stderr, flush=True)
        prompt = build_prompt(kind, **prompt_args)
        text, usage = stream_generate(session, key, model,
                                      build_parts(uri, mime, prompt, kind, fps), quiet)
        return text, usage, kind
    finally:
        if cloud_name:
            delete_file(session, key, cloud_name)
        for t in temps:
            try:
                t.unlink()
            except OSError:
                pass


def main() -> None:
    ap = argparse.ArgumentParser(description="Gemini 视频/音频内容解读")
    ap.add_argument("media", help="本地视频/音频路径、http(s) 直链或 YouTube URL")
    ap.add_argument("-o", "--output", help="输出 markdown 路径（默认 <文件名>_解读.md）")
    ap.add_argument("-m", "--model", default=os.environ.get("GEMINI_MODEL", DEFAULT_MODEL))
    ap.add_argument("--type", dest="kind", choices=("auto", "video", "audio"), default="auto",
                    help="媒体类型，默认按扩展名自动判断；对视频传 audio 则只解读其中的声音内容")
    ap.add_argument("--fps", type=float, default=DEFAULT_FPS, help="视频采样帧率，默认 1.0（音频忽略）")
    ap.add_argument("--transcript", action="store_true", help="在报告末尾附完整逐字稿（带时间戳、分说话人）")
    ap.add_argument("--focus", help="额外关心的问题，报告开头会单独回答")
    ap.add_argument("--prompt", help="完全自定义 prompt（替换内置解读模板）")
    ap.add_argument("--proxy", help=f"代理地址，如 {DEFAULT_PROXY}；传 none 强制直连")
    ap.add_argument("-q", "--quiet", action="store_true", help="不把正文实时打印到终端")
    args = ap.parse_args()

    prompt_args = {"custom": args.prompt, "focus": args.focus, "transcript": args.transcript}
    text, usage, kind = analyze(args.media, args.kind, prompt_args, args.model, args.fps,
                                resolve_proxy(args.proxy), args.quiet)

    if args.output:
        out = Path(args.output)
    elif is_url(args.media):
        out = Path(f"{'audio' if kind == 'audio' else 'video'}_解读.md")
    else:
        out = Path(args.media).with_name(Path(args.media).stem + "_解读.md")
    out.write_text(text, encoding="utf-8")
    print(f"\n[done] 报告已写入: {out}", file=sys.stderr)
    if usage:
        print(f"[usage] prompt={usage.get('promptTokenCount')} "
              f"candidates={usage.get('candidatesTokenCount')} "
              f"total={usage.get('totalTokenCount')}", file=sys.stderr)


if __name__ == "__main__":
    main()
