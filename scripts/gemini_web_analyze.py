"""用 Gemini 网页（会员额度，默认“日常帮助 · 4 Hydrogen”＋思考等级“中”）解读视频／音频，写成 Markdown。

4 Neon（更深入的分析）在网页版拒绝看视频、听音频（回“我只是一个语言模型”，2026-12-03 实测低／中都拒），不要用。

用法：
  python gemini_web_analyze.py <视频或音频路径 | YouTube 链接> [-o 输出.md]
        [--type auto|video|audio] [--transcript] [--focus "问题"] [--prompt "…" | --prompt-file p.txt]
        [--followup "追问1" --followup "追问2" …] [--model 日常帮助] [--think 中] [--timeout 900]

- 驱动专用 Chrome（与本机其他 Gemini 网页版 skill 共用配置和端口），复用同目录 scripts/gemini_web.py
  的跨会话锁、开页、选模式、上传、发送；本文件只新增“思考等级”“等文字回答”“回答转 Markdown”。
- --followup 在同一对话里依次追问（拉片时“配乐 → 音效 → 逐段对”分三步问）。
- --type audio 对视频先用 ffmpeg 抽音轨（mp3 128k 立体声，保留配乐细节）再上传。
- 最后一行打印 JSON：{"ok":true,"output":"…md","chat":"对话网址","answers":N,"chars":N}
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import gemini_web as gw  # noqa: E402  共用：锁、浏览器、开页、选模式、上传、发送
from media_analyze import build_prompt, detect_kind, is_youtube  # noqa: E402  共用：解读模板
from playwright.sync_api import sync_playwright  # noqa: E402

log = gw.log


# ---------------- 思考等级 ----------------

def set_think(page, level: str) -> None:
    """模式选择器 → 思考等级 → 低／中／高。按选项首行精确匹配（按名字“中”会误中“已选中 …Neon”）。"""
    picker = page.get_by_role("button", name=re.compile("打开模式选择器"))
    try:
        picker.wait_for(timeout=15000)
    except Exception:
        log("  ! 没有模式选择器，思考等级沿用页面当前值")
        return
    picker.click()
    page.wait_for_timeout(800)
    lv = page.get_by_role("menuitem", name="思考等级")
    if not lv.count():  # “自动”模式没有思考等级
        page.keyboard.press("Escape")
        log("  当前模式没有思考等级，跳过")
        return
    lv.hover()
    page.wait_for_timeout(1000)
    radios = page.locator("[role=menuitemradio]").filter(visible=True)
    firsts = [radios.nth(i).inner_text().strip().split("\n")[0].strip() for i in range(radios.count())]
    if level not in firsts:  # has_text 按 textContent 匹配（“中深度适中”），所以逐项取首行比对
        page.keyboard.press("Escape")
        raise SystemExit(f"思考等级里没有“{level}”，可见选项：{firsts}")
    item = radios.nth(firsts.index(level))
    if item.get_attribute("aria-checked") != "true":
        item.click()
    page.wait_for_timeout(500)
    page.keyboard.press("Escape")
    page.wait_for_timeout(300)
    log("  模式：", picker.first.inner_text().replace("\n", " ").strip())


# ---------------- 等附件处理完 ----------------

CHIP_JS = """()=>[...document.querySelectorAll('uploader-file-preview')].map(e=>({
  busy: !!e.querySelector('[role=progressbar],mat-progress-spinner,mat-spinner,.loading'),
  txt: (e.innerText||'').trim()}))"""


def wait_upload_ready(page, timeout_s: int = 900) -> None:
    """附件卡片上传后要转圈处理（60 秒视频约 30 秒），处理完才显示时长。没等完就发问，
    Gemini 会当作没有附件，回“我只是一个文本 AI”。共用的 attach_files 只等全局进度条，等不到这一步。"""
    end, t0 = time.time() + timeout_s, time.time()
    while time.time() < end:
        chips = page.evaluate(CHIP_JS)
        if chips and not any(c["busy"] for c in chips):
            log(f"  附件就绪（{int(time.time() - t0)} 秒）：{' / '.join(c['txt'] for c in chips) or '无时长'}")
            page.wait_for_timeout(1000)
            return
        page.wait_for_timeout(1500)
    raise SystemExit(f"附件 {timeout_s} 秒还没处理完；对话：{page.url}")


# ---------------- 等文字回答 ----------------

STATE_JS = """(idx)=>{
  const rs=[...document.querySelectorAll('model-response')];
  if(rs.length<=idx) return null;
  const r=rs[rs.length-1];
  const stop=[...document.querySelectorAll('button')].some(b=>/停止|Stop/.test(b.getAttribute('aria-label')||'')&&b.offsetParent);
  const mc=r.querySelector('message-content');
  return {n:rs.length, stop, text:mc?(mc.innerText||'').trim():''};
}"""


def wait_answer(page, before: int, timeout_s: int) -> None:
    end = time.time() + timeout_s
    last, stable, t0 = None, 0, time.time()
    while time.time() < end:
        page.wait_for_timeout(3000)
        st = page.evaluate(STATE_JS, before)
        if not st:
            continue
        sig = (len(st["text"]), st["stop"])
        stable = stable + 1 if sig == last else 0
        last = sig
        if st["text"] and not st["stop"] and stable >= 3:
            log(f"  回答完成（{int(time.time() - t0)} 秒，{len(st['text'])} 字）")
            return
    raise TimeoutError(f"等了 {timeout_s} 秒回答还没结束；对话：{page.url}")


# ---------------- 回答 → Markdown ----------------

MD_JS = r"""()=>{
  const rs=[...document.querySelectorAll('model-response')]; const r=rs[rs.length-1];
  const root=r.querySelector('message-content .markdown')||r.querySelector('message-content');
  const inl=(n)=>{let s='';for(const c of n.childNodes){
    if(c.nodeType===3){s+=c.textContent;continue}
    if(c.nodeType!==1)continue; const t=c.tagName.toLowerCase();
    if(t==='strong'||t==='b')s+='**'+inl(c)+'**';
    else if(t==='em'||t==='i')s+='*'+inl(c)+'*';
    else if(t==='code')s+='`'+c.textContent+'`';
    else if(t==='a')s+='['+inl(c)+']('+c.href+')';
    else if(t==='br')s+='\n';
    else if(t==='sup'||t==='source-footnote'||t==='sources-carousel-inline')continue;
    else s+=inl(c);}return s};
  const blk=(n,depth)=>{let out=[];for(const c of n.children){const t=c.tagName.toLowerCase();
    if(/^h[1-6]$/.test(t))out.push('#'.repeat(+t[1])+' '+inl(c).trim());
    else if(t==='p')out.push(inl(c).trim());
    else if(t==='ul'||t==='ol'){let k=1;const items=[];for(const li of c.children){if(li.tagName.toLowerCase()!=='li')continue;
        const mark=t==='ol'?(k++)+'. ':'- ';const pad='  '.repeat(depth);
        let head='',sub=[];for(const x of li.childNodes){const xt=x.nodeType===1?x.tagName.toLowerCase():'';
          if(xt==='ul'||xt==='ol'){const w=document.createElement('div');w.appendChild(x.cloneNode(true));sub.push(blk(w,depth+1))}
          else if(xt==='p')head+=(head?' ':'')+inl(x).trim(); else head+=x.nodeType===3?x.textContent:(x.nodeType===1?inl(x):'');}
        items.push(pad+mark+head.trim()+(sub.length?'\n'+sub.join('\n'):''));}
      out.push(items.join('\n'));}
    else if(t==='pre')out.push('```\n'+c.innerText.replace(/\n$/,'')+'\n```');
    else if(t==='blockquote')out.push(blk(c,depth).split('\n').map(l=>'> '+l).join('\n'));
    else if(t==='hr')out.push('---');
    else if(t==='table'){const rows=[...c.querySelectorAll('tr')].map(tr=>'| '+[...tr.children].map(td=>inl(td).trim().replace(/\|/g,'\\|').replace(/\n/g,' ')).join(' | ')+' |');
      if(rows.length){const n=(rows[0].match(/ \| /g)||[]).length+1;rows.splice(1,0,'|'+' --- |'.repeat(n));}out.push(rows.join('\n'));}
    else if(c.children.length)out.push(blk(c,depth));
    else if(c.innerText&&c.innerText.trim())out.push(c.innerText.trim());}
    return out.filter(Boolean).join('\n\n')};
  return root?blk(root,0):'';
}"""


def answer_md(page) -> str:
    md = page.evaluate(MD_JS) or ""
    if len(md) < 20:  # 结构变了就退回纯文字
        md = page.locator("model-response").last.locator("message-content").inner_text()
    return md.strip()


# ---------------- 主流程 ----------------

def extract_audio(src: Path) -> Path:
    if not shutil.which("ffmpeg"):
        raise SystemExit("抽音轨需要 ffmpeg")
    out = Path(tempfile.gettempdir()) / f"gemini_web_audio_{int(time.time())}.mp3"
    r = subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(src), "-vn", "-ac", "2", "-b:a", "128k", str(out)],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode or not out.exists():
        raise SystemExit("ffmpeg 抽音轨失败：" + r.stderr[-300:])
    return out


def ask(page, box, prompt: str, timeout_s: int) -> str:
    before = page.locator("model-response").count()
    uq = page.locator("user-query").count()
    gw.send(page, box, prompt)
    for _ in range(80):
        if page.locator("user-query").count() > uq or page.get_by_role("button", name=gw.STOP).filter(visible=True).count():
            break
        page.wait_for_timeout(500)
    else:
        raise SystemExit("提问没发出去（输入框或发送按钮可能改版）")
    wait_answer(page, before, timeout_s)
    return answer_md(page)


def main():
    ap = argparse.ArgumentParser(description="Gemini 网页解读视频／音频")
    ap.add_argument("media", help="本地视频／音频路径，或 YouTube 链接")
    ap.add_argument("-o", "--output")
    ap.add_argument("--type", choices=["auto", "video", "audio"], default="auto")
    ap.add_argument("--transcript", action="store_true", help="报告末尾附逐字稿")
    ap.add_argument("--focus")
    ap.add_argument("--prompt")
    ap.add_argument("--prompt-file")
    ap.add_argument("--followup", action="append", default=[], help="同一对话里的追问，可多次")
    ap.add_argument("--model", default="日常帮助", help="模式选择器首行文字，默认“日常帮助”（4 Hydrogen）；“更深入的分析”（4 Neon）不看音视频")
    ap.add_argument("--think", default="中", choices=["低", "中", "高"])
    ap.add_argument("--timeout", type=int, default=900, help="每次回答最多等几秒")
    a = ap.parse_args()

    yt = is_youtube(a.media)
    src = None if yt else Path(a.media).resolve()
    if src and not src.exists():
        raise SystemExit(f"文件不存在：{src}")
    kind = a.type if a.type != "auto" else ("video" if yt else detect_kind(src.name))
    custom = a.prompt or (Path(a.prompt_file).read_text(encoding="utf-8") if a.prompt_file else None)
    prompt = build_prompt(kind, custom, a.focus, a.transcript)
    upload = None
    if src:
        upload = extract_audio(src) if (kind == "audio" and detect_kind(src.name) == "video") else src
    else:
        prompt = f"视频链接：{a.media}\n\n" + prompt
    out = Path(a.output) if a.output else (src.with_name(src.stem + "_解读.md") if src else Path.cwd() / "youtube_解读.md")

    gw.acquire_lock(tag="gemini_web analyze")
    gw.ensure_browser()
    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{gw.PORT}")
        ctx = browser.contexts[0]
        page, box = gw.get_page(ctx, None)
        box.click()  # 模式选择器要输入框聚焦后才出现
        page.wait_for_timeout(800)
        gw.set_model(page, a.model)
        set_think(page, a.think)
        if upload:
            log(f"上传 {upload.name}（{upload.stat().st_size / 1e6:.1f} MB）…")
            gw.attach_files(page, [upload])
            wait_upload_ready(page)
            if upload != src:
                upload.unlink(missing_ok=True)  # 抽出的临时音轨已传完
        answers = []
        try:
            log("提问…")
            answers.append(("", ask(page, box, prompt, a.timeout)))
            for q in a.followup:
                log("追问…")
                answers.append((q, ask(page, box, q, a.timeout)))
        except (TimeoutError, SystemExit) as e:
            gw.RUNS.mkdir(parents=True, exist_ok=True)
            shot = gw.RUNS / f"analyze_{time.strftime('%H%M%S')}_fail.png"
            page.screenshot(path=str(shot))
            print(json.dumps({"ok": False, "error": str(e), "chat": page.url, "screenshot": str(shot),
                              "answers": len(answers)}, ensure_ascii=False))
            raise SystemExit(1)

        chat = page.url
        head = f"> 来源：{a.media}  \n> Gemini 网页 · {a.model} · 思考等级 {a.think} · {time.strftime('%Y-%m-%d %H:%M')}  \n> 对话：{chat}\n"
        body = [answers[0][1]]
        for q, ans in answers[1:]:
            body.append(f"## 追问：{q}\n\n{ans}")
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(head + "\n" + "\n\n---\n\n".join(body) + "\n", encoding="utf-8")
        page.close()
        print(json.dumps({"ok": True, "output": str(out), "chat": chat, "answers": len(answers),
                          "chars": sum(len(x[1]) for x in answers)}, ensure_ascii=False))


if __name__ == "__main__":
    main()
