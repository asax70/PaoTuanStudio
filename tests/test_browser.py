"""真浏览器 UI 验收脚本（Playwright 驱动本机 Chrome/Edge，无需下载浏览器内核）。

覆盖：F32 三栏/快捷键、F33 明暗主题持久化、F34 窄屏抽屉无横向溢出、F35 零外部网络请求、
F36 录音中刷新页面不中断、F5 行内编辑校对标记、F24 标签开关、F13 声纹注册与相似度徽标。
运行：.venv\\Scripts\\python tests/test_browser.py
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def main() -> int:
    from playwright.sync_api import sync_playwright

    port = 8785
    tmp = Path(tempfile.mkdtemp(prefix="tablelog_ui_test_"))
    env = dict(os.environ)
    env.update({
        "TABLELOG_SESSIONS_DIR": str(tmp / "sessions"),
        "TABLELOG_VOICEPRINTS_FILE": str(tmp / "vp.json"),
        "TABLELOG_SETTINGS_FILE": str(tmp / "settings.json"),
    })
    py = str(ROOT / ".venv" / "Scripts" / "python.exe")
    if not Path(py).is_file():
        py = sys.executable

    proc = subprocess.Popen(
        [py, "run.py", "--port", str(port), "--strict-port", "--no-browser", "--no-download"],
        cwd=str(ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(80):
            try:
                urllib.request.urlopen(base + "/api/state", timeout=2)
                break
            except Exception:
                time.sleep(0.2)

        ext_reqs, js_errs = [], []
        with sync_playbook_browser() as browser:
            ctx = browser.new_context(viewport={"width": 1600, "height": 1000}, accept_downloads=True)
            page = ctx.new_page()
            page.on("pageerror", lambda e: (js_errs.append(str(e)), print("[PAGEERROR]", e, flush=True)))
            page.on("console", lambda m: (js_errs.append(m.text), print("[CONSOLE-ERR]", m.text, flush=True)) if m.type == "error" else None)
            pending_reqs = set()
            def _on_req(r):
                pending_reqs.add(r.url)
                if not r.url.startswith(("http://127.0.0.1", "data:", "blob:")):
                    ext_reqs.append(r.url)
            page.on("request", _on_req)
            page.on("requestfinished", lambda r: pending_reqs.discard(r.url))
            page.on("requestfailed", lambda r: pending_reqs.discard(r.url))

            page.goto(base, wait_until="networkidle")
            page.wait_for_timeout(500)
            assert "跑团Studio" in page.title(), f"页面标题与当前品牌不符：{page.title()}"

            # 1. Ctrl+Enter 启动内置示例（先切到示例源），录音中刷新不中断（F36）
            page.select_option("#selSource", "demo:trpg")
            page.keyboard.press("Control+Enter")
            page.wait_for_timeout(3500)
            assert page.inner_text("#statusCardTitle") == "正在记录"
            # 标记来源下拉的 option 节点：状态推送（暂停）不应无谓重建下拉导致用户下拉框被收起
            page.evaluate("document.querySelector('#selSource option').__optToken = 'keep-1'")
            page.keyboard.press("Control+P")
            page.wait_for_timeout(300)
            assert page.inner_text("#statusCardTitle") == "已暂停"
            assert page.evaluate("document.querySelector('#selSource option').__optToken") == "keep-1", \
                "来源未变化的状态推送不应重建 #selSource 的 option 节点"
            page.keyboard.press("Control+P")
            page.wait_for_timeout(300)

            try:
                page.reload(wait_until="networkidle", timeout=15000)
            except Exception as _re:
                raise AssertionError(f"reload networkidle 超时，未完成请求：{sorted(pending_reqs)}") from _re
            page.wait_for_timeout(500)
            assert page.inner_text("#statusCardTitle") == "正在记录", "刷新页面后录音未继续"
            page.keyboard.press("Control+Enter")  # 停止
            for _ in range(30):
                page.wait_for_timeout(300)
                if page.inner_text("#statusCardTitle") == "待机就绪":
                    break
            assert page.inner_text("#statusCardTitle") == "待机就绪"
            print("[OK] F32/F36 快捷键与刷新页面录音不中断")

            # 2. 示例剧场快跑 + 行内编辑校对 + 标签开关
            page.click('[data-nav="demo"]')
            page.click('[data-run-demo="demo:trpg"][data-speed="2.5"]')
            page.wait_for_selector(".turn", timeout=30000)
            t0 = time.time()
            while time.time() - t0 < 35:
                page.wait_for_timeout(400)
                if page.inner_text("#statusCardTitle") == "待机就绪" and page.locator(".turn").count() >= 5:
                    break
            page.wait_for_timeout(2500)
            assert page.locator(".turn").count() >= 5

            page.locator('.turn [data-act="body"]').first.click()
            page.fill(".turn-edit-area", "这是人工校对后的内容：过一个 SAN 理智检定。")
            page.keyboard.press("Enter")
            page.wait_for_timeout(500)
            if page.locator(".meta-badge.proof").count() < 1:
                diag = page.evaluate("""() => ({
                    taCount: document.querySelectorAll('.turn-edit-area').length,
                    taValue: document.querySelector('.turn-edit-area') ? document.querySelector('.turn-edit-area').value : null,
                    active: document.activeElement ? document.activeElement.outerHTML.slice(0, 120) : null,
                    firstTurn: document.querySelector('.turn') ? document.querySelector('.turn').innerText : null,
                    toasts: Array.from(document.querySelectorAll('.toast')).map(t => t.textContent),
                })""")
                raise AssertionError(f"行内编辑 Enter 未生效：{diag}")
            tags_on = page.locator(".tag-dice, .tag-san").count()
            page.click("#swTags")
            page.wait_for_timeout(400)
            assert page.locator(".tag-dice, .tag-san").count() == 0
            page.click("#swTags")
            page.wait_for_timeout(400)
            assert page.locator(".tag-dice, .tag-san").count() > 0
            print(f"[OK] F5/F22/F23/F24 行内编辑标记已校对 + 标签开关（关闭 0 个，重开恢复 {tags_on}+ 个标签徽标）")

            # 2.5 行内编辑与标题框内按 Ctrl+Enter 只保存文本，不冒泡触发全局「开始记录」
            target_turn = page.locator(".turn").nth(1)
            target_turn.locator('[data-act="body"]').click()
            page.wait_for_selector(".turn-edit-area")
            page.fill(".turn-edit-area", "行内 Ctrl+Enter 只保存不启动录音")
            page.keyboard.press("Control+Enter")
            page.wait_for_timeout(600)
            assert page.locator(".turn-edit-area").count() == 0, "Ctrl+Enter 应结束行内编辑"
            assert page.inner_text("#statusCardTitle") == "待机就绪", "行内编辑按 Ctrl+Enter 不应启动录音"
            assert "行内 Ctrl+Enter 只保存不启动录音" in target_turn.inner_text(), "行内编辑 Ctrl+Enter 应保存文本"

            page.click("#topTitle")
            page.fill("#topTitle", "浏览器验收标题")
            page.keyboard.press("Control+Enter")
            page.wait_for_timeout(500)
            assert page.inner_text("#statusCardTitle") == "待机就绪", "标题输入框按 Ctrl+Enter 不应启动录音"
            # 刷新页面（snapshot 快照重绘）后，Run 主按钮文案与录音/续录状态一致
            try:
                page.reload(wait_until="networkidle", timeout=15000)
            except Exception as _re:
                raise AssertionError(f"reload networkidle 超时，未完成请求：{sorted(pending_reqs)}") from _re
            page.wait_for_timeout(400)
            assert page.inner_text("#runBtnLabel") == "继续记录", f"刷新后 Run 按钮文案未同步：{page.inner_text('#runBtnLabel')}"
            print("[OK] 快捷键隔离：行内编辑与标题框内 Ctrl+Enter 不会误触全局开始/停止录音；刷新后 Run 按钮状态同步")

            # 2.6 原录音默认开启、开关持久化、段落原声回听、导出区与历史卡片播放器
            page.click('.seg-btn[data-tab="run"]')
            page.wait_for_timeout(200)
            assert page.get_attribute("#swSaveAudio", "aria-checked") == "true", "保存原录音开关默认应开启"
            # 刚跑完示例场（默认录音已落盘），段落操作栏应有回听按钮
            assert page.locator('.turn [data-act="play"]').count() >= 5, "有原录音时段落应显示回听按钮"
            page.locator('.turn [data-act="play"]').first.evaluate("b => b.click()")
            page.wait_for_selector("#audioPlayBar:not([hidden])", timeout=5000)
            page.wait_for_function(
                "() => { const a = document.getElementById('audioPlayEl'); return a && !a.paused && a.readyState >= 2; }",
                timeout=10000,
            )
            assert "/api/sessions/" in page.get_attribute("#audioPlayEl", "src")
            page.wait_for_timeout(600)
            cur_t = page.evaluate("document.getElementById('audioPlayEl').currentTime")
            assert cur_t > 0, "回听播放器 currentTime 未推进（未真正播放）"
            shots_dir = Path(tempfile.gettempdir()) / "paotuan_audio_ui_shots"
            shots_dir.mkdir(exist_ok=True)
            page.screenshot(path=str(shots_dir / "segment_playback.png"))
            page.click("#btnAudioPlayClose")
            page.wait_for_timeout(200)
            assert page.is_hidden("#audioPlayBar")

            # 导出 Tab 原录音播放器
            page.click('.seg-btn[data-tab="export"]')
            page.wait_for_timeout(200)
            assert page.is_visible("#audioExportSection")
            exp_src = page.evaluate("document.getElementById('audioExportPlayer').getAttribute('src') || ''")
            assert "/audio" in exp_src, f"导出区原音播放器 src 异常：{exp_src}"
            page.click('.seg-btn[data-tab="run"]')
            page.wait_for_timeout(150)

            # 开关切换关闭 -> 刷新持久化 -> 再打开 -> 刷新持久化
            page.click("#swSaveAudio")
            page.wait_for_timeout(400)
            assert page.get_attribute("#swSaveAudio", "aria-checked") == "false"
            try:
                page.reload(wait_until="networkidle", timeout=15000)
            except Exception as _re:
                raise AssertionError(f"reload networkidle 超时，未完成请求：{sorted(pending_reqs)}") from _re
            page.wait_for_timeout(600)
            assert page.get_attribute("#swSaveAudio", "aria-checked") == "false", "关闭原录音偏好刷新后未保持"
            page.click("#swSaveAudio")
            page.wait_for_timeout(400)
            assert page.get_attribute("#swSaveAudio", "aria-checked") == "true"
            try:
                page.reload(wait_until="networkidle", timeout=15000)
            except Exception as _re:
                raise AssertionError(f"reload networkidle 超时，未完成请求：{sorted(pending_reqs)}") from _re
            page.wait_for_timeout(600)
            assert page.get_attribute("#swSaveAudio", "aria-checked") == "true", "开启原录音偏好刷新后未保持"

            # 历史记录卡片「原声」展开
            page.click('[data-nav="history"]')
            page.wait_for_selector('.hist-card [data-h="audio"]', timeout=8000)
            page.locator('.hist-card [data-h="audio"]').first.click()
            page.wait_for_timeout(300)
            assert page.locator(".hist-card .hist-audio-wrap").first.is_visible()
            page.wait_for_selector(".hist-card .hist-audio-wrap audio", timeout=5000)
            page.locator('.hist-card [data-h="audio"]').first.click()
            page.wait_for_timeout(200)
            assert page.locator(".hist-card .hist-audio-wrap audio").count() == 0, "收起原声后应销毁 audio 释放连接"
            shots_dir2 = shots_dir
            page.screenshot(path=str(shots_dir2 / "history_audio.png"))
            page.click('[data-nav="live"]')
            page.wait_for_timeout(300)
            print("[OK] 原录音默认开启 + 开关刷新持久化 + 段落原声真实播放 + 导出区/历史卡播放器")

            # 3. 声纹注册弹窗（F13/F14）
            page.locator('.turn[data-seg-id="2"] [data-act="vp"]').click()
            page.wait_for_selector("#modalOverlay:not([hidden])")
            page.locator("#modalCard input").fill("守秘人")
            page.locator('#modalCard [data-c="ok"]').click()
            page.wait_for_timeout(1000)
            page.click('[data-tab="annot"]')
            page.wait_for_timeout(200)
            assert page.locator("#vpList .vp-item").count() >= 1
            assert page.locator(".meta-badge.vp").count() >= 1
            page.click('[data-tab="run"]')
            print("[OK] F13/F14 界面声纹注册与相似度徽标显示")

            # 4. 主题切换与持久化（F33）
            page.evaluate("localStorage.removeItem('tablelogUserPreference')")
            page.evaluate("""() => {
                const p = JSON.parse(localStorage.getItem('tablelogUserPreference') || '{}');
                p.theme = 'dark'; localStorage.setItem('tablelogUserPreference', JSON.stringify(p));
            }""")
            try:
                page.reload(wait_until="networkidle", timeout=15000)
            except Exception as _re:
                raise AssertionError(f"reload networkidle 超时，未完成请求：{sorted(pending_reqs)}") from _re
            assert "dark-theme" in page.get_attribute("html", "class")
            page.evaluate("""() => {
                const p = JSON.parse(localStorage.getItem('tablelogUserPreference') || '{}');
                p.theme = 'light'; localStorage.setItem('tablelogUserPreference', JSON.stringify(p));
            }""")
            try:
                page.reload(wait_until="networkidle", timeout=15000)
            except Exception as _re:
                raise AssertionError(f"reload networkidle 超时，未完成请求：{sorted(pending_reqs)}") from _re
            assert "light-theme" in page.get_attribute("html", "class")
            print("[OK] F33 浅色/深色主题持久化生效")

            # 4.5 右侧「导出」分区一键下载验证（F29/F32）
            page.click('[data-tab="export"]')
            page.wait_for_timeout(200)
            with page.expect_download(timeout=10000) as dl_info:
                page.locator('#tabExport [data-export="md"]').click()
            fname = dl_info.value.suggested_filename
            assert fname.endswith(".md"), f"导出文件名异常：{fname}"
            page.click('[data-tab="run"]')
            print(f"[OK] F32/F29 右侧导出分区一键下载（{fname}）")

            # 4.6 模型与识别引擎抽屉（Google AI Studio Model selection 风格）
            page.click("#engineCard")
            page.wait_for_selector("#modelDrawer:not([hidden])")
            page.wait_for_timeout(300)
            assert page.inner_text("#modelDrawerTitle") == "模型与识别引擎"
            assert page.locator("#modelCardsList .m-card").count() == 3

            page.fill("#modelSearchInput", "CAM++")
            page.wait_for_timeout(120)
            assert page.locator("#modelCardsList .m-card").count() == 1
            assert page.locator('#modelCardsList .m-card[data-mid="vp"]').count() == 1

            page.fill("#modelSearchInput", "不存在的模型xyz")
            page.wait_for_timeout(120)
            assert page.locator("#modelCardsList .m-card").count() == 0
            assert page.locator("#modelEmptyState").is_visible()
            page.click("#btnModelClearFilters")
            page.wait_for_timeout(120)
            assert page.locator("#modelCardsList .m-card").count() == 3

            page.click('.md-chip[data-mcat="vp"]')
            assert page.locator("#modelCardsList .m-card").count() == 1
            page.click('.md-chip[data-mcat="refine"]')
            assert page.locator("#modelCardsList .m-card").count() == 1
            assert page.locator('#modelCardsList .m-card[data-mid="refine:qwen3_asr_1.7b"]').count() == 1
            assert "Qwen3-ASR-1.7B" in page.inner_text('#modelCardsList .m-card[data-mid="refine:qwen3_asr_1.7b"]')
            page.click('.md-chip[data-mcat="all"]')
            assert page.locator("#modelCardsList .m-card").count() == 3

            page.locator('.m-card[data-mid="vp"] [data-mact="star"]').click()
            page.click("#btnModelStarredFilter")
            assert page.locator("#modelCardsList .m-card").count() == 1
            page.click("#btnModelStarredFilter")

            page.locator('.m-card[data-mid="asr"] [data-mact="expand"]').click()
            assert page.locator('.m-card[data-mid="asr"] .m-expand-panel').is_visible()
            assert page.locator('.m-card[data-mid="asr"] .m-exp-file').count() >= 4

            page.locator('.m-card[data-mid="vp"] .m-card-title').click()
            assert "selected" in page.locator('.m-card[data-mid="vp"]').get_attribute("class")
            page.keyboard.press("Escape")
            page.wait_for_timeout(150)
            assert page.locator("#modelDrawer").is_hidden()
            print("[OK] 模型与识别引擎抽屉：搜索/分类/收藏/详情展开/选中与 Esc 关闭均正常")

            # 4.6b 离线精修重转：右侧滑出面板（与模型抽屉同风格）、互斥跳转与 Esc 关闭
            page.click('[data-nav="history"]')
            page.wait_for_selector('.hist-card [data-h="refine"]', timeout=8000)
            page.locator('.hist-card [data-h="refine"]').first.click()
            page.wait_for_selector("#refineDrawer:not([hidden])", timeout=5000)
            page.wait_for_timeout(350)
            page.wait_for_function("() => document.getElementById('refineEnvBar').textContent.indexOf('正在检查') === -1", timeout=10000)
            assert page.is_hidden("#modalOverlay"), "精修必须使用右侧抽屉而非居中弹窗"
            rect = page.evaluate("() => { const r = document.getElementById('refineDrawer').getBoundingClientRect(); return { right: r.right, width: r.width, vw: window.innerWidth }; }")
            assert abs(rect["right"] - rect["vw"]) < 2 and rect["width"] > 400, f"抽屉未贴合右侧滑出：{rect}"
            assert page.inner_text("#refineTargetDesc").strip() != ""
            assert page.is_visible("#refineHotwords") and page.is_visible("#btnRefineStart")
            # 热词输入框聚焦时按 Esc 也可关闭抽屉
            page.click("#refineHotwords")
            page.keyboard.press("Escape")
            page.wait_for_timeout(200)
            assert page.is_hidden("#refineDrawer")
            # 重新打开 -> 模型管理跳转模型抽屉并互斥
            page.locator('.hist-card [data-h="refine"]').first.click()
            page.wait_for_selector("#btnRefineManageModel", timeout=5000)
            page.click("#btnRefineManageModel")
            page.wait_for_selector("#modelDrawer:not([hidden])", timeout=5000)
            page.wait_for_timeout(200)
            assert page.is_hidden("#refineDrawer"), "跳去模型管理后精修抽屉应关闭（互斥）"
            assert page.locator('.md-chip[data-mcat="refine"]').evaluate("el => el.classList.contains('active')")
            page.keyboard.press("Escape")
            page.wait_for_timeout(150)
            assert page.is_hidden("#modelDrawer")
            page.click('[data-nav="live"]')
            page.wait_for_timeout(200)
            print("[OK] 离线精修右侧滑出抽屉：样式骨架、热词框内 Esc、模型管理互斥跳转均正常")

            # 4.7 输入框闲置冰湖彩蛋（完全按 Google AI Studio 官方 ZgM5id 参数与触发规则验收）
            cfg = page.evaluate("window.__tablelogLake.config()")
            assert cfg["Okb"] == 6000 and cfg["xBd"] == 6000 and cfg["ylc"] == 5500 and cfg["lOd"] == 800
            assert cfg["prewarmLeadMs"] == 1000 and cfg["firstSceneDelaySec"] == 0.7
            assert cfg["sceneGapMinSec"] == 1.2 and cfg["sceneGapMaxSec"] == 2.2
            durs = {s["id"]: s["durationSec"] for s in cfg["scenes"]}
            assert durs == {"ice-fishing": 34, "kite-flying": 27, "ice-hockey": 28, "ice-skating": 26.5}
            assert set(cfg["modKeys"]) == {"Alt", "CapsLock", "Control", "Meta", "Shift", "Tab"}

            # 官方场景时间轴：冻实后 0.7s 空场开场、单场时长后清场留随机 1.2–2.2s 空场、洗牌不重复上一场
            page.evaluate("window.__tablelogLake.trigger(); window.__tablelogLake.complete()")
            # complete 后 tl.ma=true 且 gap=0.7，步进 0.7s 应开出第一场
            st_tl0 = page.evaluate("window.__tablelogLake.stepTimeline(0.7)")
            first_scene = st_tl0["sceneId"]
            assert first_scene in durs, f"0.7s 开场间隔后应开出洗牌场景：{st_tl0}"
            st_tl1 = page.evaluate(f"window.__tablelogLake.stepTimeline({durs[first_scene] - 1.4})")
            assert st_tl1["sceneId"] == first_scene, "场景应在 durationSec 结束前保持当前场"
            st_tl2 = page.evaluate("window.__tablelogLake.stepTimeline(1.5)")
            assert st_tl2["sceneId"] is None and 1.2 <= st_tl2["sceneGap"] <= 2.2, f"场景结束应进入 1.2–2.2s 空场：{st_tl2}"
            st_tl3 = page.evaluate("window.__tablelogLake.stepTimeline(2.25)")
            assert st_tl3["sceneId"] in durs and st_tl3["sceneId"] != first_scene, f"下一场不得与上一场重复：{st_tl3}"

            # 关闭开关后手动触发也不播放
            assert page.locator("#swIdleLake").get_attribute("aria-checked") == "true"
            page.click("#swIdleLake")
            assert page.locator("#swIdleLake").get_attribute("aria-checked") == "false"
            assert page.evaluate("window.__tablelogLake.trigger()") is False
            assert page.locator("#frozenLakeOverlay").is_hidden()

            # 打开开关：真实闲置计时（测试缩短到 600ms）自动从 waiting 进入 freezing
            page.click("#swIdleLake")
            page.evaluate("window.__tablelogLake.setDelay(600)")
            page.mouse.move(10, 10)
            page.evaluate("document.activeElement && document.activeElement.blur()")
            page.wait_for_timeout(1750)
            st_idle = page.evaluate("window.__tablelogLake.state()")
            assert st_idle["phase"] == "freezing" and st_idle["freeze"] > 0.05, f"6s 计时（测试缩短）后应进入 freezing：{st_idle}"

            # complete 进入 frozen；修饰键 Shift 按官方规则不融化冰面
            page.evaluate("window.__tablelogLake.complete(); window.__tablelogLake.scene('ice-fishing')")
            page.mouse.move(10, 10)
            page.wait_for_timeout(100)
            assert page.evaluate("window.__tablelogLake.state()")["phase"] == "frozen"
            page.keyboard.press("Shift")
            page.wait_for_timeout(120)
            assert page.evaluate("window.__tablelogLake.state()")["phase"] == "frozen", "Shift 属于官方 JLe 修饰键，只重置计时不得解冻"

            # 点击输入框外部：官方规则只重置待机计时，不融化已冻结的冰面
            page.mouse.click(400, 28)
            page.wait_for_timeout(120)
            assert page.evaluate("window.__tablelogLake.state()")["phase"] == "frozen", "点击输入框外部不应触发解冻"

            # 鼠标悬停进输入框：官方规则是 dim（冰面 0.22 / 小人 0）180ms 过渡，不是解冻
            page.mouse.move(20, 20)
            page.wait_for_timeout(300)
            page.hover("#partialBox")
            page.wait_for_function("window.__tablelogLake.state().dim >= 0.99", timeout=2000)
            st_hover = page.evaluate("window.__tablelogLake.state()")
            assert st_hover["phase"] == "frozen" and st_hover["dim"] >= 0.99 and st_hover["dimMode"] is True, f"悬停应进入 dim 而非解冻：{st_hover}"
            # 移出输入框：220ms 恢复
            page.mouse.move(10, 10)
            page.wait_for_function("window.__tablelogLake.state().dim <= 0.01", timeout=2000)
            assert page.evaluate("window.__tablelogLake.state()")["phase"] == "frozen"

            # 点击输入框内部：800ms 从点击点径向解冻回 waiting，并进入下一轮（hasCycled=True）
            page.locator("#partialBox").click()
            page.wait_for_timeout(100)
            st_thaw = page.evaluate("window.__tablelogLake.state()")
            assert st_thaw["phase"] == "thawing", f"点击输入框内应立即进入 thawing：{st_thaw}"
            assert page.inner_text("#statusCardTitle") == "待机就绪"
            page.wait_for_timeout(1000)
            assert page.locator("#frozenLakeOverlay").is_hidden(), "800ms 解冻结束后覆盖层必须隐藏回 waiting"
            assert page.evaluate("window.__tablelogLake.state()")["phase"] == "waiting"

            # 普通非修饰键键盘唤醒：frozen -> thawing
            page.evaluate("window.__tablelogLake.trigger(); window.__tablelogLake.complete()")
            page.mouse.move(10, 10)
            page.wait_for_timeout(80)
            page.keyboard.press("x")
            page.wait_for_timeout(80)
            assert page.evaluate("window.__tablelogLake.state()")["phase"] == "thawing"
            page.wait_for_timeout(1000)
            assert page.locator("#frozenLakeOverlay").is_hidden()

            # 官方右上角 Hide frozen lake 按钮：写入 sessionStorage 后本会话不再自动结冰
            page.evaluate("window.__tablelogLake.trigger(); window.__tablelogLake.complete()")
            page.wait_for_selector("#frozenLakeDismissBtn:not([hidden])")
            assert page.locator("#frozenLakeDismissBtn").is_visible()
            page.locator("#frozenLakeDismissBtn").click(force=True)
            page.wait_for_timeout(100)
            assert page.locator("#frozenLakeOverlay").is_hidden()
            page.evaluate("window.__tablelogLake.setDelay(120)")
            page.wait_for_timeout(600)
            assert page.evaluate("window.__tablelogLake.state()")["phase"] == "waiting", "session 隐藏后即使过空闲阈值也不应再结冰"
            page.evaluate("window.__tablelogLake.resetSessionDismiss(); window.__tablelogLake.resetDelay()")

            # 场景 ID 兼容测试钩子（含专属雪堡场景）
            page.evaluate("window.__tablelogLake.trigger(); window.__tablelogLake.complete(); window.__tablelogLake.scene('snow-maze-build')")
            assert page.evaluate("window.__tablelogLake.state()")["sceneId"] == "snow-maze-build"
            page.evaluate("window.__tablelogLake.thawNow()")

            # 开关关闭刷新后持久保持关闭，测试后恢复开启
            page.click("#swIdleLake")
            try:
                page.reload(wait_until="networkidle", timeout=15000)
            except Exception as _re:
                raise AssertionError(f"reload networkidle 超时，未完成请求：{sorted(pending_reqs)}") from _re
            page.wait_for_timeout(300)
            assert page.locator("#swIdleLake").get_attribute("aria-checked") == "false", "关闭冰湖动画后刷新应持久保持关闭"
            page.click("#swIdleLake")
            print("[OK] 闲置冰湖小动画：官方 6s/5.5s/800ms 参数、修饰键/框外点击不解冻、悬停 dim、框内点击径向解冻、session 隐藏均符合规则")

            # 4.8 机主混麦双路采集 + 线下手动/声纹模式切换 + 现场录声纹面板
            auto0 = page.get_attribute("#swVpAuto", "aria-checked")
            page.click("#btnSpkModeManual")
            page.wait_for_function("document.getElementById('swVpAuto').getAttribute('aria-checked') === 'false'")
            assert "active" in (page.get_attribute("#btnSpkModeManual", "class") or "")
            assert "active" not in (page.get_attribute("#btnSpkModeVp", "class") or "")

            # 手动模式开启时切到声纹再点当前发言人快捷身份：应自动回到手动指定模式并归属该身份
            page.click("#btnSpkModeVp")
            page.wait_for_function("document.getElementById('swVpAuto').getAttribute('aria-checked') === 'true'")
            chips = page.locator("#runSpeakerChips .spk-pill")
            assert chips.count() >= 2
            second_spk = chips.nth(1).inner_text().strip()
            chips.nth(1).click()
            page.wait_for_function(f"document.getElementById('speakerPillLabel').textContent === {json.dumps(second_spk)}")
            page.wait_for_function("document.getElementById('swVpAuto').getAttribute('aria-checked') === 'false'", timeout=4000)

            # 现场录声纹表单与空名拦截（不真正占用声卡 6 秒）
            page.click('[data-tab="annot"]')
            page.wait_for_timeout(200)
            assert page.locator("#vpLiveName").is_visible() and page.locator("#vpLiveSource").is_visible()
            if page.locator("#btnStartVpLive").is_enabled():
                page.fill("#vpLiveName", "   ")
                page.click("#btnStartVpLive")
                page.wait_for_timeout(400)
                assert "声纹名字" in page.inner_text("#toastBox")
                page.fill("#vpLiveName", "")

            # 双路混麦开关：内录源可开启并持久化到后端，切回麦克风源自动禁用
            page.click('[data-tab="run"]')
            loop_id = page.evaluate("Array.from(document.querySelectorAll('#selSource optgroup')).filter(g => g.label.includes('内录')).flatMap(g => Array.from(g.querySelectorAll('option')).map(o => o.value))[0] || ''")
            if loop_id:
                page.select_option("#selSource", loop_id)
                page.wait_for_timeout(400)
                assert page.locator("#swCompanionMic").is_enabled(), "内录来源下应允许开启混入我的麦克风"
                if page.get_attribute("#swCompanionMic", "aria-checked") != "true":
                    page.click("#swCompanionMic")
                page.wait_for_function("document.getElementById('swCompanionMic').getAttribute('aria-checked') === 'true'")
                assert page.locator("#companionMicSelectWrap").is_visible()
                # 选中非默认麦克风时持久同步到后端
                opt_vals = page.evaluate("Array.from(document.querySelectorAll('#selCompanionMic option')).map(o => o.value)")
                if len(opt_vals) > 1:
                    page.select_option("#selCompanionMic", opt_vals[1])
                    page.wait_for_timeout(300)
                # 关闭开关恢复默认
                page.click("#swCompanionMic")
                page.wait_for_function("document.getElementById('swCompanionMic').getAttribute('aria-checked') === 'false'")
                assert page.locator("#companionMicSelectWrap").is_hidden()
                page.select_option("#selSource", "demo:trpg")
                page.wait_for_timeout(400)
                assert page.locator("#swCompanionMic").is_disabled(), "主来源为示例/麦克风时不应允许叠加第二路麦克风"
            # 恢复原来的自动归属状态
            cur_auto = page.get_attribute("#swVpAuto", "aria-checked")
            if (auto0 == "true") != (cur_auto == "true"):
                page.click('[data-tab="annot"]')
                page.click("#swVpAuto")
                page.wait_for_timeout(200)
                page.click('[data-tab="run"]')
            print("[OK] 机主双路混麦开关、手动/声纹归属切换（选身份自动转手动）、现场录声纹表单均符合预期")

            # 5. 窄屏 390px 抽屉与零横向溢出（F34）
            page.set_viewport_size({"width": 390, "height": 844})
            page.wait_for_timeout(200)
            page.click("#btnMobileMenu")
            page.wait_for_timeout(200)
            assert page.locator("#leftNav.drawer-open").count() == 1
            page.click('[data-nav="live"]')
            page.wait_for_timeout(200)
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            page.click("#btnToggleRight")
            page.wait_for_timeout(200)
            assert page.locator(".right-panel.drawer-open, #rightPanel.drawer-open").count() >= 1
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            page.keyboard.press("Escape")
            # 窄屏下模型抽屉与冰湖覆盖层均不产生横向溢出
            page.evaluate("document.getElementById('engineCard').click()")
            page.wait_for_selector("#modelDrawer:not([hidden])")
            page.wait_for_timeout(250)
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            page.keyboard.press("Escape")
            print("[OK] F34 手机窄屏抽屉开合正常、零横向溢出（含模型抽屉）")

            assert not ext_reqs, f"界面发出了外部网络请求：{ext_reqs}"
            assert not js_errs, f"页面出现 JS 错误：{js_errs}"
            print("[OK] F35 界面零外部网络请求、零 JS 报错")

        print("\n浏览器 UI 验收全部通过！")
        return 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=8)
        except Exception:
            proc.kill()
        shutil.rmtree(tmp, ignore_errors=True)


from contextlib import contextmanager

@contextmanager
def sync_playbook_browser():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        try:
            b = p.chromium.launch(channel="chrome", headless=True)
        except Exception:
            b = p.chromium.launch(channel="msedge", headless=True)
        try:
            yield b
        finally:
            b.close()


if __name__ == "__main__":
    sys.exit(main())
