"""Gemini 网页生成（生图／生视频／生音乐）：Playwright 经 CDP 驱动专用真 Chrome，用会员额度。

用法：
  python gemini_web.py --mode image --prompt "…" --out <目录> [--name 文件名前缀] [--attach a.png b.png]
  python gemini_web.py --mode video --prompt-file p.txt --out <目录>
  python gemini_web.py --mode music --prompt "…" --out <目录>
  python gemini_web.py --check            # 只检查登录和工具菜单
  改图：把上一张图作为 --attach 新开对话（旧对话网址重开时历史常加载不出来，不依赖它）

输出：最后一行是 JSON：{"ok":true,"files":[...],"chat":"对话网址","text":"回答文字摘要"}
gemini-image / gemini-video / gemini-music 三个 skill 各带一份完全相同的副本（单独安装也能用），改动时三份一起改。
锁文件、Chrome 配置是三份共用的，所以从哪个 skill 调用都会互相排队。
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

from playwright.sync_api import sync_playwright  # noqa: E402

HOME = Path(os.path.expanduser("~"))
# 与 video-publish 共用同一个专用 Chrome（同一配置、同一端口），Google 只需登录一次
PROFILE = HOME / ".video-publish" / "chrome-profile"
PORT = 9333
RUNS = HOME / ".gemini-web" / "runs"
CHROME_CANDIDATES = [
    Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
    Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
    HOME / r"AppData\Local\Google\Chrome\Application\chrome.exe",
]
APP = "https://gemini.google.com/app"

# 菜单里的工具名（2026-12 网页中文界面）。制作图片在一级菜单，视频／音乐在“更多工具”二级菜单
TOOL = {"image": "制作图片", "video": "制作视频", "music": "制作音乐"}
TIMEOUT = {"image": 240, "video": 900, "music": 480}


def log(*a):
    print(*a, flush=True)


# ---------------- 跨会话锁：同一时间只让一个任务用这个 Chrome ----------------

LOCK = HOME / ".gemini-web" / "chrome.lock"


def _pid_alive(pid: int) -> bool:
    try:
        import ctypes
        k = ctypes.windll.kernel32
        h = k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong()
        k.GetExitCodeProcess(h, ctypes.byref(code))
        k.CloseHandle(h)
        return code.value == 259  # STILL_ACTIVE
    except Exception:
        return True


def acquire_lock(wait_s: int = 1800, tag: str = "") -> None:
    """其他会话（或 video-publish 以外的 Gemini 脚本）正在用时排队等，不抢同一个浏览器。"""
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    end = time.time() + wait_s
    told = False
    while True:
        try:
            fd = os.open(str(LOCK), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, json.dumps({"pid": os.getpid(), "since": time.time(), "tag": tag}).encode())
            os.close(fd)
            import atexit
            atexit.register(release_lock)
            return
        except FileExistsError:
            try:
                info = json.loads(LOCK.read_text(encoding="utf-8"))
            except Exception:
                info = {"pid": 0, "since": 0}
            if not _pid_alive(int(info.get("pid", 0))) or time.time() - info.get("since", 0) > 3600:
                LOCK.unlink(missing_ok=True)  # 持有者已退出或超时，视为残留
                continue
            if time.time() > end:
                raise SystemExit(f"BUSY：Gemini 专用 Chrome 正被 pid {info.get('pid')}（{info.get('tag', '')}）占用，等了 {wait_s // 60} 分钟仍未释放")
            if not told:
                log(f"排队：Chrome 正被 pid {info.get('pid')}（{info.get('tag', '')}）使用，等它结束…")
                told = True
            time.sleep(5)


def release_lock() -> None:
    try:
        if LOCK.exists() and json.loads(LOCK.read_text(encoding="utf-8")).get("pid") == os.getpid():
            LOCK.unlink()
    except Exception:
        pass


# ---------------- 浏览器 ----------------

def _port_open() -> bool:
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{PORT}/json/version", timeout=1).read()
        return True
    except Exception:
        return False


def ensure_browser() -> None:
    if _port_open():
        return
    chrome = next((c for c in CHROME_CANDIDATES if c.exists()), None)
    if not chrome:
        raise SystemExit("未找到 Chrome")
    PROFILE.mkdir(parents=True, exist_ok=True)
    subprocess.Popen(
        [str(chrome), f"--user-data-dir={PROFILE}", f"--remote-debugging-port={PORT}",
         "--remote-debugging-address=127.0.0.1", "--no-first-run", "--no-default-browser-check",
         "--start-maximized", "about:blank"],
        creationflags=getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    for _ in range(60):
        if _port_open():
            return
        time.sleep(0.5)
    raise SystemExit("Chrome 远程调试端口未就绪（可能已有同配置 Chrome 在运行但没开调试端口，关掉再试）")


def get_page(ctx, chat: str | None):
    """开新对话页。页面偶尔只加载出精简版（没有模式选择器、没有历史），等不到就刷新重来。"""
    page = ctx.new_page()  # 每次用自己的新标签页，不碰别人开着的 Gemini 页
    page.bring_to_front()
    box = page.locator("rich-textarea [contenteditable=true]").first
    for attempt in range(3):
        try:
            page.goto(chat or APP, wait_until="domcontentloaded")
        except Exception as e:  # 代理偶发断连
            log("  打开失败：", str(e).splitlines()[0][:100])
            page.wait_for_timeout(3000)
            continue
        try:
            box.wait_for(timeout=40000)
        except Exception:
            if "accounts.google.com" in page.url or page.get_by_text(re.compile("^登录$|^Sign in$")).count():
                raise SystemExit("NOT_LOGGED_IN：请在专用 Chrome 里登录 Google 账号后重跑")
            continue
        tools = page.get_by_role("button", name="上传和工具")
        try:
            tools.wait_for(timeout=20000)
            return page, box
        except Exception:
            log(f"  页面没完整加载，刷新重试（{attempt + 1}）")
    page.close()
    raise SystemExit("Gemini 页面多次没完整加载，检查网络／代理后再试")


# ---------------- 工具与上传 ----------------

def open_tools(page):
    page.keyboard.press("Escape")
    page.get_by_role("button", name="上传和工具").click()
    page.get_by_role("menuitem", name="上传文件").wait_for(timeout=8000)


def select_tool(page, mode: str) -> None:
    name = TOOL[mode]
    open_tools(page)
    item = page.get_by_role("menuitemcheckbox", name=name)
    if not item.count() or not item.first.is_visible():
        more = page.get_by_role("menuitem", name="更多工具")
        more.focus()
        page.keyboard.press("ArrowRight")
        item = page.get_by_role("menuitemcheckbox", name=name)
        item.first.wait_for(timeout=8000)
    if item.first.get_attribute("aria-checked") != "true":
        item.first.click()
    else:
        page.keyboard.press("Escape")
    # 等输入框占位文字切到对应工具（如“描述要创作的音乐”），避免工具还没生效就发出去
    for _ in range(20):
        ph = page.evaluate("()=>{const e=document.querySelector('rich-textarea [data-placeholder], rich-textarea p');return e?(e.getAttribute('data-placeholder')||''):''}")
        if ph and ph != "问问 Gemini":
            break
        page.wait_for_timeout(500)
    page.wait_for_timeout(800)


def set_option(page, label: str, value: str) -> None:
    """工具栏下拉选项：音乐的 时长／人声／流派，视频的 比例 等。value 为菜单里的原文。"""
    page.locator("input-area-v2 button, input-container button", has_text=label).last.click()
    page.wait_for_timeout(800)
    item = page.locator("[role=menuitem],[role=menuitemradio],[role=option],[role=menuitemcheckbox]").filter(
        visible=True).filter(has_text=re.compile(r"^\s*" + re.escape(value)))
    if not item.count():
        opts = page.locator("[role=menuitem],[role=menuitemradio],[role=option]").filter(visible=True)
        names = [opts.nth(i).inner_text().strip().split("\n")[0] for i in range(opts.count())]
        page.keyboard.press("Escape")
        raise SystemExit(f"选项“{label}”里没有“{value}”，可选：{names}")
    item.first.click()
    page.wait_for_timeout(500)


def set_model(page, name: str) -> None:
    """模式选择器：自动／日常帮助／更深入的分析／代码和复杂工作（按菜单开头文字匹配）。"""
    picker = page.get_by_role("button", name=re.compile("打开模式选择器"))
    try:
        picker.wait_for(timeout=15000)
    except Exception:
        log("  ! 页面没加载出模式选择器（网络不稳时常见），沿用默认模式")
        return
    picker.click()
    page.wait_for_timeout(800)
    item = page.locator("[role=menuitem],[role=menuitemradio],[role=option]").filter(visible=True).filter(
        has_text=re.compile(r"^\s*" + re.escape(name)))
    if not item.count():
        page.keyboard.press("Escape")
        raise SystemExit(f"模式选择器里没有“{name}”")
    item.first.click()
    page.wait_for_timeout(600)


def attach_files(page, files: list[Path]) -> None:
    open_tools(page)
    with page.expect_file_chooser(timeout=15000) as fc:
        page.get_by_role("menuitem", name="上传文件").click()
    fc.value.set_files([str(f) for f in files])
    # 等附件真正处理完：卡片出现，且每张卡片 uploader-file-preview 里不再转圈
    # （视频等大文件上传后卡片内部还要处理几十秒，提前发送 Gemini 会当作没附件）
    page.wait_for_timeout(3000)
    busy_sel = "[role=progressbar], mat-progress-spinner, mat-spinner, .loading"
    for i in range(300):
        cards = page.locator("uploader-file-preview")
        n = cards.count()
        busy = page.locator(busy_sel).filter(visible=True).count()
        busy += sum(cards.nth(k).locator(busy_sel).count() for k in range(n))
        if n >= len(files) and not busy:
            break
        if not n and not busy and i > 10:
            break  # 界面改版、没有卡片元素时不死等
        page.wait_for_timeout(1000)
    else:
        log("  ! 附件 5 分钟还没处理完，照常发送")


# ---------------- 发送与等待 ----------------

STOP = re.compile("停止|Stop")


def send(page, box, prompt: str) -> None:
    # 切工具后输入框的无障碍名称会变（如“描述要创作的音乐”），这里按结构重新定位
    box = page.locator("rich-textarea [contenteditable=true]").first
    box.click()
    lines = prompt.split("\n")
    for i, line in enumerate(lines):
        if line:
            page.keyboard.insert_text(line)
        if i < len(lines) - 1:
            page.keyboard.press("Shift+Enter")
    page.wait_for_timeout(500)
    send_btn = page.get_by_role("button", name=re.compile("^(发送|Send)"))
    if send_btn.count() and send_btn.first.is_enabled():
        send_btn.first.click()
    else:
        page.keyboard.press("Enter")


MEDIA_JS = """(idx)=>{
  const rs=[...document.querySelectorAll('model-response')]; const r=rs[rs.length-1];
  if(!r||rs.length<=idx) return null;
  const imgs=[...r.querySelectorAll('img')].filter(i=>i.complete&&i.naturalWidth>=256)
     .map(i=>({src:i.currentSrc||i.src,w:i.naturalWidth,h:i.naturalHeight}));
  const media=[...r.querySelectorAll('video,audio')].map(m=>({tag:m.tagName.toLowerCase(),src:m.currentSrc||m.src||(m.querySelector('source')||{}).src||'',dur:m.duration}));
  const stop=[...document.querySelectorAll('button')].some(b=>/停止|Stop/.test(b.getAttribute('aria-label')||'')&&b.offsetParent);
  const mc=r.querySelector('message-content')||r;
  return {n:rs.length,imgs,media,stop,text:(mc.innerText||'').trim()};
}"""


def wait_result(page, mode: str, before: int, timeout_s: int):
    end = time.time() + timeout_s
    last = None
    stable = 0
    while time.time() < end:
        page.wait_for_timeout(3000)
        st = page.evaluate(MEDIA_JS, before)
        if not st:
            continue
        have = st["imgs"] if mode == "image" else [m for m in st["media"] if m["src"]]
        sig = (len(st["imgs"]), len(st["media"]), len(st["text"]), st["stop"])
        stable = stable + 1 if sig == last else 0
        last = sig
        if have and not st["stop"] and stable >= 2:
            return st
        # 纯文字回答（拒绝／额度用尽／容量已满／追问）也要能结束；“生成中”这类过渡文字继续等
        pending = re.search(r"正在(生成|制作|创作)|生成中|几分钟|稍候|请稍等", st["text"]) and not re.search(r"稍后再试|上限|无法", st["text"])
        if not have and not st["stop"] and st["text"] and not pending and stable >= 6:
            return st
    raise TimeoutError(f"等了 {timeout_s} 秒还没出结果；对话：{page.url}")


# ---------------- 取文件 ----------------

MIME = {"image": ("image/",), "video": ("video/",), "music": ("audio/", "video/")}
# 下载按钮若弹菜单，选哪一项（音乐：视频｜纯音频 MP3）
MENU_PREF = {"music": "纯音频", "video": "视频", "image": "下载"}


def _is_file(r, mode: str) -> bool:
    ct = r.headers.get("content-type", "")
    return ct.startswith(MIME[mode]) and "usercontent" in r.url and r.request.method == "GET"


def _try_download_buttons(page, out: Path, name: str, mode: str) -> list[Path]:
    """点页面自带的下载按钮，接住它拉取的原始文件（完整尺寸／MP3）。
    经 CDP 接入时浏览器那次下载会挂住、按钮随后一直禁用，所以每个按钮只点一次，菜单项要一次选对。"""
    resp = page.locator("model-response").last
    btns = resp.get_by_role("button", name=re.compile("^(下载|Download)", re.I))
    saved = []
    for i in range(btns.count()):
        b = btns.nth(i)
        try:
            b.scroll_into_view_if_needed(timeout=3000)
            for _ in range(30):
                if b.is_enabled():
                    break
                page.wait_for_timeout(1000)
            got = []
            handler = lambda r: got.append(r) if _is_file(r, mode) else None  # noqa: E731
            page.on("response", handler)
            b.click(timeout=10000)
            page.wait_for_timeout(1200)
            menu = page.locator("[role=menuitem]").filter(visible=True)
            if menu.count():
                pick = menu.filter(has_text=MENU_PREF[mode])
                (pick.first if pick.count() else menu.first).click(timeout=5000)
            for _ in range(90):
                if got:
                    break
                page.wait_for_timeout(1000)
            page.remove_listener("response", handler)
            if not got:
                log("  下载按钮没拉到文件")
                continue
            r = got[-1]
            body = r.body()
            ct = r.headers.get("content-type", "").split(";")[0]
        except Exception as e:
            log("  下载按钮失败：", str(e).splitlines()[0][:120])
            page.keyboard.press("Escape")
            continue
        if len(body) < 1000:
            continue
        p = out / f"{name}_{len(saved) + 1}{EXT.get(ct, '.bin')}"
        p.write_bytes(body)
        saved.append(p)
    return saved


FETCH_JS = """async (src)=>{
  const r=await fetch(src,{credentials:'include'}); const b=await r.blob();
  return await new Promise(ok=>{const fr=new FileReader(); fr.onload=()=>ok({type:b.type,data:fr.result}); fr.readAsDataURL(b);});
}"""

CANVAS_JS = """(src)=>{
  const i=[...document.querySelectorAll('model-response img')].find(x=>(x.currentSrc||x.src)===src);
  const c=document.createElement('canvas'); c.width=i.naturalWidth; c.height=i.naturalHeight;
  c.getContext('2d').drawImage(i,0,0); return {type:'image/png',data:c.toDataURL('image/png')};
}"""

EXT = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp", "video/mp4": ".mp4",
       "audio/mpeg": ".mp3", "audio/mp4": ".m4a", "audio/wav": ".wav", "audio/x-wav": ".wav", "video/webm": ".webm"}


def _fetch_src(page, src: str, out: Path, stem: str, mode: str) -> Path | None:
    # 在页面里 fetch（走浏览器的代理和登录态；Playwright 自己的请求不走代理会超时）
    for js in ([FETCH_JS, CANVAS_JS] if mode == "image" else [FETCH_JS]):
        try:
            r = page.evaluate(js, src)
            raw = base64.b64decode(r["data"].split(",", 1)[1])
            if len(raw) < 1000:
                continue
            p = out / (stem + EXT.get(r["type"].split(";")[0], ".bin"))
            p.write_bytes(raw)
            return p
        except Exception as e:
            log("  取文件失败：", str(e).splitlines()[0][:120])
    return None


def collect(page, st, mode: str, out: Path, name: str) -> list[Path]:
    out.mkdir(parents=True, exist_ok=True)
    files = _try_download_buttons(page, out, name, mode)
    if files:
        return files
    srcs = [i["src"] for i in st["imgs"]] if mode == "image" else [m["src"] for m in st["media"] if m["src"]]
    for k, s in enumerate(dict.fromkeys(srcs), 1):
        p = _fetch_src(page, s, out, f"{name}_{k}", mode)
        if p:
            files.append(p)
    return files


def to_mp3(files: list[Path]) -> list[Path]:
    """音乐若只拿到 mp4（带封面的视频版），用 ffmpeg 抽成 MP3，保留原 mp4。"""
    outl = []
    for f in files:
        if f.suffix.lower() in (".mp4", ".m4a", ".webm"):
            mp3 = f.with_suffix(".mp3")
            r = subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(f), "-vn", "-c:a", "libmp3lame",
                                "-b:a", "320k", str(mp3)], capture_output=True)
            if r.returncode == 0 and mp3.exists():
                outl.append(mp3)
                continue
        outl.append(f)
    return outl


# ---------------- 主流程 ----------------

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=list(TOOL))
    ap.add_argument("--prompt")
    ap.add_argument("--prompt-file")
    ap.add_argument("--attach", nargs="*", default=[])
    ap.add_argument("--out")
    ap.add_argument("--name", default=None)
    ap.add_argument("--timeout", type=int)
    ap.add_argument("--opt", action="append", default=[], metavar="标签=值",
                    help="工具栏选项，可多次：音乐 时长=短版|标准、人声=纯音乐|开启人声、流派=电影配乐 等")
    ap.add_argument("--model", default="自动",
                    help="模式选择器里的模式（账号全局记忆，别的会话可能改成 Neon），默认每次切回“自动”；"
                         "Neon（更深入的分析）下生图/改图常被回“我只是文本 AI”")
    ap.add_argument("--retries", type=int, default=1, help="没拿到文件（如模型莫名拒绝）时新开对话重试次数")
    ap.add_argument("--check", action="store_true")
    a = ap.parse_args()

    acquire_lock(tag=f"gemini_web {a.mode or 'check'}")
    ensure_browser()
    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{PORT}")
        ctx = browser.contexts[0]
        page, box = get_page(ctx, None)

        if a.check:
            open_tools(page)
            page.get_by_role("menuitem", name="更多工具").focus()
            page.keyboard.press("ArrowRight")
            page.wait_for_timeout(1200)
            items = page.locator("[role=menuitemcheckbox]").filter(visible=True)
            names = [items.nth(i).inner_text().strip() for i in range(items.count())]
            page.keyboard.press("Escape")
            acct = page.get_by_role("link", name=re.compile("Google 账号")).first
            txt = acct.inner_text() if acct.count() else ""
            plan = "Ultra" if "Ultra" in txt else ("Pro" if "Pro" in txt else "?")
            print(json.dumps({"ok": True, "plan": plan, "tools": names}, ensure_ascii=False))
            page.close()
            return

        if not a.mode or not a.out or not (a.prompt or a.prompt_file):
            ap.error("需要 --mode、--out 和 --prompt/--prompt-file")
        prompt = a.prompt or Path(a.prompt_file).read_text(encoding="utf-8")
        out = Path(a.out)
        name = a.name or f"gemini_{a.mode}_{time.strftime('%H%M%S')}"
        attach = [Path(x).resolve() for x in a.attach]
        for f in attach:
            if not f.exists():
                raise SystemExit(f"附件不存在：{f}")

        for attempt in range(a.retries + 1):
            if attempt:
                log(f"没拿到文件，新开对话重试（第 {attempt} 次）…")
                old = page
                page, box = get_page(ctx, None)
                old.close()
            if a.model:
                set_model(page, a.model)
            select_tool(page, a.mode)
            for kv in a.opt:
                k, v = kv.split("=", 1)
                set_option(page, k.strip(), v.strip())
            if attach:
                attach_files(page, attach)
            before = page.locator("model-response").count()
            uq = page.locator("user-query").count()
            log(f"发送（{TOOL[a.mode]}）…")
            send(page, box, prompt)
            for _ in range(80):  # 确认已发出（视频提交较慢）：出现新提问／对话网址／停止按钮，或输入框已清空
                if (page.locator("user-query").count() > uq or "/app/" in page.url
                        or page.get_by_role("button", name=STOP).filter(visible=True).count()
                        or not page.locator("rich-textarea [contenteditable=true]").first.inner_text().strip()):
                    break
                page.wait_for_timeout(500)
            else:
                raise SystemExit("提示词没发出去（输入框或发送按钮可能改版），用 pwexec 看页面")
            st = wait_result(page, a.mode, before, a.timeout or TIMEOUT[a.mode])
            files = collect(page, st, a.mode, out, name)
            if files and a.mode == "music":
                files = to_mp3(files)
            if files:
                break
        res = {"ok": bool(files), "files": [str(f) for f in files], "chat": page.url,
               "text": st["text"][:400]}
        if not files:
            res["error"] = "没拿到文件：可能是额度用尽、内容被拒或页面改版，看 text 和截图"
            RUNS.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(RUNS / f"{name}_fail.png"))
            res["screenshot"] = str(RUNS / f"{name}_fail.png")
        else:
            page.close()  # 成功就关掉自己的标签页；失败的留着给人看
        print(json.dumps(res, ensure_ascii=False))


if __name__ == "__main__":
    main()
