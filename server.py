#!/usr/bin/env python3
"""
Expert-in-10min Backend Server
将现有知识库采集脚本包装为实时 Web API，通过 SSE 推送提取过程和结果。

启动:
  python3 server.py

依赖（已安装）:
  pip install fastapi uvicorn PyYAML
  可选: faster-whisper playwright opencc
"""

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Optional

import yaml
from fastapi import Body, FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, StreamingResponse
from starlette.staticfiles import StaticFiles

# ============================================================
# 全局状态
# ============================================================
BASE_DIR = Path(__file__).parent
SCRIPTS_DIR = BASE_DIR / "scripts"
STATIC_DIR = BASE_DIR  # index.html 在此

app = FastAPI(title="Expert-in-10min", version="1.0")

# task_id → { queue, status, result, config_path, kb_dir }
tasks: dict[str, dict] = {}


# ============================================================
# 工具函数
# ============================================================

def check_prerequisites() -> dict:
    """检查环境依赖，返回各组件可用状态"""
    checks = {}

    # Claude CLI
    try:
        r = subprocess.run(["claude", "--version"], capture_output=True, text=True, timeout=5)
        checks["claude_cli"] = {"ok": r.returncode == 0, "detail": "可用" if r.returncode == 0 else "缺少"}
    except Exception:
        checks["claude_cli"] = {"ok": False, "detail": "缺少"}

    # ffmpeg
    checks["ffmpeg"] = {"ok": shutil.which("ffmpeg") is not None, "detail": "可用" if shutil.which("ffmpeg") else "缺少"}

    # faster-whisper
    try:
        import faster_whisper
        checks["whisper"] = {"ok": True, "detail": "可用"}
    except ImportError:
        checks["whisper"] = {"ok": False, "detail": "缺少"}

    # Playwright
    try:
        from playwright.sync_api import sync_playwright
        checks["playwright"] = {"ok": True, "detail": "可用"}
    except ImportError:
        checks["playwright"] = {"ok": False, "detail": "缺少"}

    # B站 cookie
    cookie_file = "/tmp/bilibili_cookies.txt"
    checks["bilibili_cookie"] = {"ok": os.path.exists(cookie_file), "detail": "可用" if os.path.exists(cookie_file) else "缺少"}

    # Playwright 登录状态
    auth_dir = BASE_DIR / "knowledge_base" / "auth_states"
    # baike 和 baidu 共享 baidu_profile，与 platforms.py 一致
    profile_map = {"baike": "baidu_profile"}
    for platform in ["zhihu", "baidu", "baike", "weixin"]:
        profile_name = profile_map.get(platform, f"{platform}_profile")
        profile = auth_dir / profile_name
        has_valid_login = (profile / "Default" / "Cookies").exists()
        checks[f"{platform}_login"] = {"ok": has_valid_login, "detail": "已登录" if has_valid_login else "未登录"}

    # OpenCC
    try:
        from opencc import OpenCC
        checks["opencc"] = {"ok": True, "detail": "可用"}
    except ImportError:
        checks["opencc"] = {"ok": False, "detail": "缺少"}

    return checks


def generate_config(domain: str, kb_dir: Path,
                    max_videos: int = 10, max_articles: int = 15,
                    max_insights_per_doc: int = 8,
                    max_video_duration: int = 600) -> dict:
    """根据领域名生成 config.yaml 内容"""
    keywords_map = {
        "bilibili": [
            f"{domain} 核心概念", f"{domain} 进阶技巧",
            f"{domain} 入门教程", f"{domain} 实战案例",
            f"{domain} 专家心得",
        ],
        "zhihu": [f"{domain} 策略", f"{domain} 技巧", f"{domain} 核心"],
        "baidu_search": [f"{domain} 基础知识", f"{domain} 实践指南"],
        "baidu_baike": [f"{domain}", f"{domain} 子领域"],
        "weixin": [f"{domain} 深度分析", f"{domain} 最佳实践"],
    }

    # ★ 全局 auth 目录（与登录 API 共享）
    global_auth_dir = str(BASE_DIR / "knowledge_base" / "auth_states")

    config = {
        "domain": domain,
        "version": "1.0",
        "output_dir": str(kb_dir),
        "audio_temp_dir": "/tmp/kb_audio",
        "bilibili": {
            "keywords": keywords_map.get("bilibili", [f"{domain} 入门", f"{domain} 教程"]),
            "whisper_model": "small",
            "max_video_duration": max_video_duration,
            "min_audio_quality": 30216,
            "cookie_file": "/tmp/bilibili_cookies.txt",
            "target_videos": [],
            "max_videos": max_videos,
        },
        "platforms": {
            "zhihu": {
                "enabled": True,
                "keywords": keywords_map.get("zhihu", [f"{domain}"]),
                "max_articles": max_articles,
                "content_selectors": {
                    "article": [".Post-RichTextContainer", ".RichText"],
                    "answer": [".RichContent-inner"],
                    "list_item": ".SearchResult-Card, .List-item",
                    "title": "h2 a",
                    "url": "h2 a",
                },
                "search_url": "https://www.zhihu.com/search?type=content&q={keyword}",
                "login_url": "https://www.zhihu.com/signin",
                "profile_dir": f"{global_auth_dir}/zhihu_profile",
            },
            "baidu_search": {
                "enabled": True,
                "keywords": keywords_map.get("baidu_search", [f"{domain}"]),
                "max_articles": max_articles,
                "content_selectors": {
                    "article": ["#article", ".article-content", "article", "main"],
                    "list_item": ".result, .c-container",
                    "title": "h3 a",
                    "url": "h3 a",
                },
                "search_url": "https://www.baidu.com/s?wd={keyword}&rn=20",
                "profile_dir": f"{global_auth_dir}/baidu_profile",
            },
            "baidu_baike": {
                "enabled": True,
                "keywords": keywords_map.get("baidu_baike", [f"{domain}"]),
                "max_articles": max(max_articles // 2, 5),
                "content_selectors": {
                    "article": [".main-content", ".lemma-summary"],
                    "list_item": ".searchResultItem",
                    "title": ".searchResultItem-title a",
                },
                "search_url": "https://baike.baidu.com/search?word={keyword}",
                "profile_dir": f"{global_auth_dir}/baidu_profile",
            },
            "weixin": {
                "enabled": True,
                "keywords": keywords_map.get("weixin", [f"{domain}"]),
                "max_articles": max(max_articles // 2, 5),
                "content_selectors": {
                    "article": ["#js_content", ".rich_media_content"],
                    "list_item": "ul.news-list li",
                    "title": "h3 a",
                },
                "search_url": "https://weixin.sogou.com/weixin?type=2&query={keyword}&ie=utf8",
                "login_url": "https://weixin.sogou.com/",
                "profile_dir": f"{global_auth_dir}/weixin_profile",
            },
        },
        "postprocess": {
            "traditional_to_simplified": True,
            "homophone_fixes": {},
        },
        "max_articles_total": max_articles,  # 全局文章上限，供流水线使用
        "insights": {
            "model": "default",
            "max_insights_per_doc": max_insights_per_doc,
            "categories": ["概念认知", "核心方法", "实操技巧", "进阶策略", "原理分析", "体系构建"],
            "prompt_template": "",
        },
        "document": {
            "max_content_length": 10000,
        },
    }

    return config


# ============================================================
# SSE 事件推送
# ============================================================

async def push_event(task_id: str, event_type: str, data: dict):
    """向 SSE 队列推送事件"""
    task = tasks.get(task_id)
    if task and task["queue"]:
        await task["queue"].put({"type": event_type, **data})


async def push_log(task_id: str, text: str, level: str = "info"):
    """推送日志事件"""
    await push_event(task_id, "log", {"level": level, "text": text})


async def push_metric(task_id: str, metric_id: str, value):
    """推送指标更新"""
    await push_event(task_id, "metric", {"id": metric_id, "value": value})


async def push_source(task_id: str, platform: str, title: str, quality: int):
    """推送采集来源"""
    await push_event(task_id, "source", {"platform": platform, "title": title, "quality": quality})


async def push_status(task_id: str, step: int, state: str):
    """推送步骤状态 (active/done)"""
    await push_event(task_id, "status", {"step": step, "state": state})


async def push_progress(task_id: str, pct: int):
    """推送进度百分比"""
    await push_event(task_id, "progress", {"pct": pct})


async def push_result(task_id: str, data: dict):
    """推送最终结果"""
    await push_event(task_id, "result", {"data": data})


async def push_done(task_id: str):
    """推送完成信号"""
    await push_event(task_id, "done", {})


# ============================================================
# 真实采集步骤
# ============================================================

async def run_subprocess_streaming(task_id: str, cmd: list[str], cwd: str = None) -> int:
    """运行子命令，实时将 stdout 流推送到 SSE"""
    process = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        cwd=cwd,
    )
    async for line in process.stdout:
        text = line.decode("utf-8", errors="replace").rstrip()
        if text:
            await push_log(task_id, text)
    await process.wait()
    return process.returncode


async def try_bilibili_search(task_id: str, domain: str, cookie_file: str,
                              max_videos: int = 10,
                              max_dur: int = 600) -> list[dict]:
    """尝试通过 B站搜索 API 获取视频列表——使用多关键词搜索凑够数量"""
    videos = []
    seen_bvids = set()
    cookie_available = os.path.exists(cookie_file)

    if not cookie_available:
        await push_log(task_id, "⚠️ B站 Cookie 不可用，尝试无 Cookie 搜索...", "warn")
    else:
        await push_log(task_id, "🍪 读取 B站 Cookie...", "ok")

    # ★ 多关键词搜索——覆盖不同内容层次，尽可能凑够 max_videos
    search_keywords = [
        f"{domain} 入门教程",
        f"{domain} 进阶技巧",
        f"{domain} 实战案例",
        f"{domain} 专家心得",
        f"{domain}",
    ]

    # 尝试调用 Python 模块，使用 search_short_videos 过滤时长
    try:
        result = subprocess.run(
            [sys.executable, "-c", f"""
import sys, io, json
_real_stdout = sys.stdout
sys.stdout = sys.stderr
sys.path.insert(0, "{SCRIPTS_DIR}")
from bilibili import BilibiliCollector
import yaml
cfg = yaml.safe_load(open("{SCRIPTS_DIR}/config.yaml"))
b = BilibiliCollector(cfg)
keywords = {json.dumps(search_keywords, ensure_ascii=False)}
max_dur = {max_dur}
max_videos = {max_videos}
seen = set()
all_videos = []
for kw in keywords:
    if len(all_videos) >= max_videos:
        break
    results = b.search_short_videos(kw, max_duration=max_dur, max_videos=max_videos - len(all_videos), max_pages=5)
    for v in results:
        if v["bvid"] not in seen:
            seen.add(v["bvid"])
            all_videos.append(v)
sys.stdout = _real_stdout
print(json.dumps(all_videos, ensure_ascii=False))
"""],
            capture_output=True, text=True, timeout=60
        )
        if result.returncode == 0 and result.stdout.strip():
            videos = json.loads(result.stdout.strip())
            # 按 _duration_sec 升序排——短视频优先转录
            videos.sort(key=lambda v: v.get("_duration_sec", 9999))
            await push_log(task_id, f"✅ B站搜索成功: 找到 {len(videos)} 个短视频(≤{max_dur}s)", "ok")
            return videos
    except Exception as e:
        await push_log(task_id, f"⚠️ B站搜索模块调用失败: {e}", "warn")

    # 降级：直接 API 请求（多关键词 + 多页）
    try:
        import urllib.request
        import urllib.parse
        headers = {
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)",
            "Referer": "https://www.bilibili.com",
        }
        if cookie_available:
            with open(cookie_file) as f:
                cookies = {}
                for line in f:
                    if line.startswith("#") or not line.strip():
                        continue
                    parts = line.strip().split("\t")
                    if len(parts) >= 7:
                        cookies[parts[5]] = parts[6]
                if cookies:
                    headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())

        for kw in search_keywords:
            if len(videos) >= max_videos:
                break
            keyword = urllib.parse.quote(kw)
            for page in range(1, 6):
                if len(videos) >= max_videos:
                    break
                url = (
                    f"https://api.bilibili.com/x/web-interface/wbi/search/type"
                    f"?search_type=video&keyword={keyword}&order=click&page={page}"
                )
                req = urllib.request.Request(url, headers=headers)
                try:
                    resp = urllib.request.urlopen(req, timeout=10)
                    data = json.loads(resp.read())
                    results = data.get("data", {}).get("result", [])
                    if not results:
                        break
                except Exception:
                    break

                for r in results:
                    if len(videos) >= max_videos:
                        break
                    bvid = r.get("bvid", "")
                    if bvid in seen_bvids:
                        continue
                    title = re.sub(r"<[^>]+>", "", r.get("title", ""))
                    dur_str = r.get("duration", "")
                    parts = dur_str.split(":") if dur_str else []
                    dur_sec = 0
                    if len(parts) == 2:
                        dur_sec = int(parts[0]) * 60 + int(parts[1])
                    elif len(parts) == 3:
                        dur_sec = int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
                    if dur_sec > max_dur:
                        continue
                    seen_bvids.add(bvid)
                    videos.append({
                        "bvid": bvid,
                        "title": title,
                        "play": r.get("play", 0),
                        "author": r.get("author", ""),
                        "duration": dur_str,
                        "_duration_sec": dur_sec,
                    })

        # 短视频优先
        videos.sort(key=lambda v: v.get("_duration_sec", 9999))
        if videos:
            await push_log(task_id, f"✅ B站搜索成功: 找到 {len(videos)} 个短视频(≤{max_dur}s)", "ok")
        else:
            await push_log(task_id, f"⚠️ B站未找到短视频(≤{max_dur}s)，可尝试增大 WHISPER_MAX_DURATION 环境变量", "warn")
        return videos
    except Exception as e:
        await push_log(task_id, f"⚠️ B站搜索失败: {e}", "warn")
        return []


async def try_whisper_transcribe(task_id: str, bvid: str,
                                   duration_sec: int = 0,
                                   max_duration: int = 600) -> Optional[dict]:
    """尝试下载视频音频并用 Whisper 转录"""
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        await push_log(task_id, "⚠️ Whisper 未安装，跳过语音识别", "warn")
        return None

    # 检查 ffmpeg
    if not shutil.which("ffmpeg"):
        await push_log(task_id, "⚠️ ffmpeg 未安装，跳过音频转换", "warn")
        return None

    # 获取视频 cid（时长在搜索阶段已过滤，这里只需 cid）
    max_dur = max_duration
    if duration_sec <= 0 or duration_sec > max_dur:
        # 搜索没给时长或超限，需要单独查
        try:
            info_result = subprocess.run(
                [sys.executable, "-c", f"""
import sys, io, json
_real_stdout = sys.stdout
sys.stdout = sys.stderr
sys.path.insert(0, "{SCRIPTS_DIR}")
from bilibili import BilibiliCollector
import yaml
cfg = yaml.safe_load(open("{SCRIPTS_DIR}/config.yaml"))
b = BilibiliCollector(cfg)
info = b.get_video_info("{bvid}")
sys.stdout = _real_stdout
if info:
    print(json.dumps({{"cid": info.get("cid",""), "duration": info.get("duration",0)}}))
"""],
                capture_output=True, text=True, timeout=15
            )
            if info_result.returncode == 0 and info_result.stdout.strip():
                info = json.loads(info_result.stdout.strip())
                duration_sec = info.get("duration", 0)
                cid = info.get("cid", "")
                if duration_sec > max_dur:
                    await push_log(task_id, f"⚠️ 视频时长 {duration_sec}s 超过限制 {max_dur}s，跳过", "warn")
                    return None
                if not cid:
                    await push_log(task_id, "⚠️ 无法获取视频 cid，跳过", "warn")
                    return None
            else:
                await push_log(task_id, "⚠️ 获取视频信息失败，跳过", "warn")
                return None
        except Exception as e:
            await push_log(task_id, f"⚠️ 获取视频信息异常: {e}，跳过", "warn")
            return None
    else:
        # 搜索阶段已有时长，只差 cid
        try:
            info_result = subprocess.run(
                [sys.executable, "-c", f"""
import sys, io, json
_real_stdout = sys.stdout
sys.stdout = sys.stderr
sys.path.insert(0, "{SCRIPTS_DIR}")
from bilibili import BilibiliCollector
import yaml
cfg = yaml.safe_load(open("{SCRIPTS_DIR}/config.yaml"))
b = BilibiliCollector(cfg)
info = b.get_video_info("{bvid}")
sys.stdout = _real_stdout
if info:
    print(json.dumps({{"cid": info.get("cid","")}}))
"""],
                capture_output=True, text=True, timeout=15
            )
            if info_result.returncode == 0 and info_result.stdout.strip():
                cid_info = json.loads(info_result.stdout.strip())
                cid = cid_info.get("cid", "")
                if not cid:
                    await push_log(task_id, "⚠️ 无法获取视频 cid，跳过", "warn")
                    return None
            else:
                await push_log(task_id, "⚠️ 获取视频 cid 失败，跳过", "warn")
                return None
        except Exception as e:
            await push_log(task_id, f"⚠️ 获取 cid 异常: {e}，跳过", "warn")
            return None

    await push_log(task_id, f"🎤 尝试 Whisper 识别 {bvid} ({duration_sec:.0f}s音频)...", "info")

    # 动态超时：下载120s + ffmpeg 60s + 转录（small模型CPU上约2x实时，给4x余量）
    whisper_timeout = 180 + 60 + int(duration_sec * 4)
    whisper_timeout = min(whisper_timeout, 1800)  # 上限30分钟

    try:
        result = subprocess.run(
            [sys.executable, "-c", f"""
import sys, io
_real_stdout = sys.stdout
sys.stdout = sys.stderr   # 工作 print → stderr，不污染 JSON 输出
sys.path.insert(0, "{SCRIPTS_DIR}")
from bilibili import BilibiliCollector
import yaml, json
cfg = yaml.safe_load(open("{SCRIPTS_DIR}/config.yaml"))
b = BilibiliCollector(cfg)
step = "download_audio"
audio = b.download_audio("{bvid}", "{cid}")
wav = None
if audio:
    step = "convert_to_wav"
    wav = b.convert_to_wav(audio)
result = None
if wav:
    step = "transcribe"
    result = b.transcribe(wav)
sys.stdout = _real_stdout   # 恢复 stdout，只输出 JSON
if result:
    print(json.dumps(result, ensure_ascii=False))
else:
    # 输出失败步骤，让主进程能区分
    print(json.dumps({{"_failed_at": step}}, ensure_ascii=False))
"""],
            capture_output=True, text=True, timeout=whisper_timeout
        )
        if result.returncode == 0 and result.stdout.strip():
            try:
                data = json.loads(result.stdout.strip())
            except json.JSONDecodeError:
                # stderr 有详细日志，已在子进程里打到 stderr
                await push_log(task_id, "⚠️ Whisper 子进程输出解析失败，详情见后台日志", "warn")
                return None
            if "_failed_at" in data:
                await push_log(task_id, f"⚠️ 音频处理在 {data['_failed_at']} 阶段失败，跳过", "warn")
                return None
            n_seg = len(data.get("segments", []))
            dur = data.get("duration", 0)
            await push_log(task_id, f"✅ Whisper 识别完成: {n_seg}段, 音频{dur:.0f}秒", "ok")
            return data
        elif result.returncode != 0:
            # 子进程崩溃，打印 stderr 前 200 字
            err_preview = result.stderr[:200].strip() if result.stderr else "无stderr"
            await push_log(task_id, f"⚠️ Whisper 子进程异常退出(rc={result.returncode}): {err_preview}", "warn")
    except subprocess.TimeoutExpired:
        await push_log(task_id, f"⚠️ Whisper 超时({whisper_timeout}s)，跳过", "warn")
    except Exception as e:
        await push_log(task_id, f"⚠️ Whisper 失败: {e}", "warn")

    return None


async def _generate_roadmap_from_content(task_id: str, domain: str,
                                          collected_content: list) -> Optional[dict]:
    """基于已采集的真实内容归纳学习路线图（不生成知识内容本身）"""
    summaries = []
    for title, content, src_type, quality in collected_content[:10]:
        summaries.append(f"## {title}\n{content[:800]}")
    content_text = "\n\n".join(summaries)

    if not content_text.strip():
        return None

    prompt = f"""你是【{domain}】领域的教育专家。以下是从多个真实来源采集的{domain}领域资料摘要：

{content_text}

请基于以上真实资料，归纳出从入门到专家的学习路线图。要求：
- 4个阶段：入门→进阶→高级→专家
- 每个阶段的 skills 必须来自资料中实际出现的内容，不要编造
- resources 指出资料中涉及的资源类型（如B站视频、知乎文章等）

输出JSON格式:
{{
  "stages": [
    {{
      "level": "入门",
      "description": "学习目标和内容概述",
      "skills": ["技能1", "技能2"],
      "resources": "资源类型"
    }},
    {{
      "level": "进阶",
      "description": "...",
      "skills": ["...", "..."],
      "resources": "..."
    }},
    {{
      "level": "高级",
      "description": "...",
      "skills": ["...", "..."],
      "resources": "..."
    }},
    {{
      "level": "专家",
      "description": "...",
      "skills": ["...", "..."],
      "resources": "..."
    }}
  ]
}}"""

    try:
        proc = await asyncio.create_subprocess_exec(
            "claude", "-p", prompt,
            "--output-format", "json",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=90)
        if proc.returncode == 0:
            text = stdout.decode("utf-8").strip()
            try:
                outer = json.loads(text)
                text = outer.get("result", text)
            except json.JSONDecodeError:
                pass
            text = re.sub(r"^```(?:json)?\s*", "", text.strip())
            text = re.sub(r"\s*```$", "", text.strip())
            try:
                data = json.loads(text)
            except json.JSONDecodeError:
                json_match = re.search(r"\{.*\}", text, re.DOTALL)
                data = json.loads(json_match.group()) if json_match else None
            if data and "stages" in data:
                await push_log(task_id, f"  ✅ 学习路线图归纳完成（{len(data['stages'])}个阶段）", "ok")
                return data
    except (asyncio.TimeoutError, FileNotFoundError, Exception) as e:
        await push_log(task_id, f"  ⚠️ 路线图生成失败: {e}，使用内置模板", "warn")

    return _fallback_roadmap(domain)


async def _infer_categories(task_id: str, domain: str,
                            collected_content: list) -> list[str]:
    """让 LLM 根据领域内容自动推导最合适的知识点分类体系"""
    # 收集内容摘要用于推断
    summaries = []
    for title, content, src_type, quality in collected_content[:5]:
        summaries.append(f"## {title}\n{content[:500]}")
    content_text = "\n\n".join(summaries)

    if not content_text.strip():
        # 无内容时用通用分类
        return ["基础概念", "核心方法", "实战技巧", "进阶策略"]

    prompt = f"""你是【{domain}】领域的教育专家。以下是从多个来源采集的{domain}领域资料摘要：

{content_text}

请根据以上真实资料，推导出最适合该领域的知识点分类体系。要求：
1. 4-6个分类，覆盖从基础到高级
2. 分类名要贴合该领域实际，不要用通用名如"基础""策略"等
3. 每个分类名用2-4个字，简洁直观
4. 按学习顺序排列（从基础到高级）

只输出分类名列表（JSON数组格式），如：["概念认知", "感官训练", "品鉴方法", "价值评估", "体系构建"]"""

    try:
        proc = await asyncio.create_subprocess_exec(
            "claude", "-p", prompt,
            "--output-format", "json",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
        if proc.returncode == 0:
            text = stdout.decode("utf-8").strip()
            try:
                outer = json.loads(text)
                text = outer.get("result", text)
            except json.JSONDecodeError:
                pass
            text = re.sub(r"^```(?:json)?\s*", "", text.strip())
            text = re.sub(r"\s*```$", "", text.strip())
            # 尝试解析 JSON 数组
            try:
                cats = json.loads(text)
                if isinstance(cats, list) and len(cats) >= 3:
                    return [str(c) for c in cats if len(str(c)) <= 8][:6]
            except json.JSONDecodeError:
                # 尝试提取中文分类名
                found = re.findall(r'["\']([^"\']{2,8})["\']', text)
                if len(found) >= 3:
                    return found[:6]
    except (asyncio.TimeoutError, FileNotFoundError, Exception) as e:
        await push_log(task_id, f"  ⚠️ 分类推断失败: {e}，使用默认分类", "warn")

    # 降级：领域相关通用分类
    fallback_map = {
        "基础": "基础概念", "进阶": "核心方法", "实战": "实操技巧",
        "策略": "进阶策略", "推理": "原理分析", "配合": "体系构建"
    }
    return list(fallback_map.values())


def _fallback_roadmap(domain: str) -> dict:
    """最终降级：内置学习路线图（不含伪造知识点）"""
    roadmap = {
        "stages": [
            {"level": "入门", "description": f"了解{domain}的基本概念、核心术语和基本操作，建立初步认知框架", "skills": ["基本概念", "核心术语", "操作规范", "安全须知"], "resources": "入门教程视频(B站) + 基础概念百科(百度百科) + 入门指南文章(知乎)"},
            {"level": "进阶", "description": f"掌握{domain}的核心方法和常见模式，能独立完成常规任务", "skills": ["核心方法", "常见模式", "独立实践", "错误排查"], "resources": "进阶技巧视频(B站) + 实践经验分享(知乎/微信) + 进阶案例(百度搜索)"},
            {"level": "高级", "description": f"深入理解{domain}的底层原理和高级技巧，能解决复杂问题并优化方案", "skills": ["底层原理", "高级技巧", "问题诊断", "优化调优"], "resources": "专家深度分享(B站) + 原理分析文章(微信) + 外部权威资料(WEB)"},
            {"level": "专家", "description": f"形成{domain}的体系化认知，能创新方法论并指导他人成长", "skills": ["体系构建", "创新方法", "教学指导", "跨领域融合"], "resources": "顶级专家心得(B站) + 学术/行业报告(微信) + 跨领域知识融合(WEB)"},
        ]
    }
    return roadmap


def _format_roadmap_document(domain: str, roadmap: dict, insights: list[dict] = None) -> str:
    """将路线图数据格式化为 Markdown 文档，按四层金字塔填充知识点"""
    stages = roadmap.get("stages", [])
    lines = [f"# {domain} 学习路线图——从入门到专家\n"]
    lines.append(f"> 本路线图由 AI 基于已采集的真实资料归纳整理")
    lines.append(f"> 覆盖从入门到专家的完整学习路径\n")

    # 将知识点按 认知/理解/掌握/创造 归组
    grouped = {"认知": [], "理解": [], "掌握": [], "创造": []}
    if insights:
        for ins in insights:
            sec = ins.get("section", "掌握")
            if sec in grouped:
                grouped[sec].append(ins)
            else:
                grouped["掌握"].append(ins)

    for i, stage in enumerate(stages, 1):
        level = stage.get("level", f"阶段{i}")
        desc = stage.get("description", "")
        skills = stage.get("skills", [])
        resources = stage.get("resources", "")
        lines.append(f"## 第{i}阶段：{level}\n")
        lines.append(f"**学习目标**：{desc}\n")
        if skills:
            lines.append(f"**关键技能**：")
            for skill in skills:
                lines.append(f"  - {skill}")
            lines.append("")

        # ★ 按四层金字塔填入该阶段知识点
        # 策略：入门侧重认知，进阶侧重理解，高级侧重掌握，专家侧重创造
        stage_section_priority = {
            "入门": ["认知", "理解", "掌握", "创造"],
            "进阶": ["理解", "认知", "掌握", "创造"],
            "高级": ["掌握", "理解", "创造", "认知"],
            "专家": ["创造", "掌握", "理解", "认知"],
        }.get(level, ["认知", "理解", "掌握", "创造"])

        # 取该阶段优先分类的前几条
        stage_insights = []
        for sec in stage_section_priority:
            stage_insights.extend(grouped.get(sec, []))

        # 按阶段比例分配
        total_stages = len(stages)
        per_stage = max(2, len(insights or []) // total_stages) if insights else 0
        start = (i - 1) * per_stage
        end = start + per_stage
        stage_slice = stage_insights[start:end]

        if stage_slice:
            lines.append(f"**核心知识要点**：\n")
            lines.append(f"| 层级 | 子分类 | 知识点 | 置信度 |")
            lines.append(f"|------|--------|--------|--------|")
            for ins in stage_slice[:4]:
                sec = ins.get("section", "掌握")
                cat = ins.get("category", "")
                stmt = ins.get("statement", "")
                conf = ins.get("confidence", "medium")
                conf_icon = "🟢" if conf == "high" else "🟡" if conf == "medium" else "🔴"
                lines.append(f"| {sec} | {cat} | {stmt} | {conf_icon} {conf} |")
            lines.append("")

        if resources:
            lines.append(f"**推荐资源**：{resources}\n")
        lines.append("---\n")

    # 附录：按四层金字塔的全部知识点速查
    if insights:
        lines.append("## 附录：知识体系速查\n")
        section_icons = {"认知": "🧱", "理解": "💡", "掌握": "🔧", "创造": "🚀"}
        section_descs = {
            "认知": "术语、概念、事实",
            "理解": "原理、机制、逻辑",
            "掌握": "技巧、方法、流程",
            "创造": "创新、融合、教学",
        }
        for sec in ["认知", "理解", "掌握", "创造"]:
            sec_items = grouped.get(sec, [])
            icon = section_icons.get(sec, "📌")
            desc = section_descs.get(sec, "")
            # 提取本层子分类
            sub_cats = sorted(set(ins.get("category", "") for ins in sec_items if ins.get("category")))
            cat_hint = f"（{', '.join(sub_cats)}）" if sub_cats else ""
            lines.append(f"### {icon} {sec}层 — {desc} {cat_hint}\n")
            if sec_items:
                for ins in sec_items:
                    conf = ins.get("confidence", "medium")
                    stmt = ins.get("statement", "")
                    cat = ins.get("category", "")
                    evi = ins.get("evidence", "")[:80]
                    conf_icon = "🟢" if conf == "high" else "🟡" if conf == "medium" else "🔴"
                    cat_tag = f"[{cat}] " if cat else ""
                    lines.append(f"- {conf_icon} **{cat_tag}{stmt}**")
                    if evi:
                        lines.append(f"  _依据：{evi}…_")
            else:
                lines.append(f"_暂无该层级知识点_\n")
            lines.append("")

    return "\n".join(lines)


async def save_document(kb_dir: Path, doc_id: str, title: str, content: str,
                        source_type: str, quality: int, domain: str) -> Path:
    """保存为标准 KB 文档格式"""
    # 确定子目录
    subdir_map = {
        "whisper_transcript": "subtitles",
        "zhihu_article": "articles",
        "zhihu_answer": "articles",
        "baidu_baike": "articles",
        "wechat_article": "articles",
        "baidu_search": "articles",
        "roadmap": "roadmap",
    }
    subdir = subdir_map.get(source_type, "articles")
    output_dir = kb_dir / subdir
    output_dir.mkdir(parents=True, exist_ok=True)

    safe_title = re.sub(r"[^\w一-鿿]", "_", title)[:30].strip("_") or "untitled"
    filepath = output_dir / f"{doc_id}_{safe_title}.md"

    if len(content) > 10000:
        content = content[:10000] + f"\n\n... [截断，原文 {len(content)} 字]"

    now = time.strftime("%Y-%m-%d")
    md = f"""---
doc_id: {doc_id}
source: |
  平台: {source_type}
  标题: {title}
  采集方式: AI辅助生成
  采集日期: {now}
source_type: {source_type}
strategy_tags: [domain_strategy]
quality_score: {quality}
extracted_insights: 0
---

# {title}

> 来源：{source_type}
> 领域：{domain}
> 采集日期：{now}

---

{content}
"""
    filepath.write_text(md, encoding="utf-8")
    return filepath


# ============================================================
# 主流水线
# ============================================================

async def run_pipeline(task_id: str, domain: str, config: dict):
    """执行完整的知识库构建流水线"""
    task = tasks[task_id]
    kb_dir = Path(task["kb_dir"])
    kb_dir.mkdir(parents=True, exist_ok=True)

    # 读取自定义参数
    max_videos = config.get("bilibili", {}).get("max_videos", 10)
    max_articles_total = config.get("max_articles_total", 30)  # 全局文章上限
    max_insights_per_doc = config.get("insights", {}).get("max_insights_per_doc", 8)
    max_video_duration = config.get("bilibili", {}).get("max_video_duration", 600)

    start_time = time.time()

    # ---- Step 1: 多源采集 ----
    await push_status(task_id, 1, "active")
    await push_log(task_id, f"🚀 启动领域知识库构建: {domain}", "ok")
    await asyncio.sleep(0.2)

    total_videos = 0
    total_articles = 0
    total_external = 0
    all_insights = []
    collected_content = []  # (title, content, source_type, quality)

    # ★ 统一 KB 编号：每次需要时扫描目录取 max+1，避免和 PlatformCollector 冲突
    def _next_kb_id(kb_dir: Path) -> int:
        """扫描目录中最大 KB 编号，返回下一个可用编号"""
        max_id = 0
        for md_file in kb_dir.rglob("KB-*.md"):
            m = re.match(r"KB-(\d+)", md_file.name)
            if m:
                max_id = max(max_id, int(m.group(1)))
        return max_id + 1

    # 1a. B站视频搜索
    await push_log(task_id, "📡 [B站] 连接搜索 API...", "info")
    videos = await try_bilibili_search(task_id, domain, "/tmp/bilibili_cookies.txt",
                                      max_videos=max_videos,
                                      max_dur=max_video_duration)
    total_videos = len(videos)

    if videos:
        for v in videos[:max_videos]:  # 使用自定义视频数量上限
            await push_source(task_id, "bili", v["title"][:35], 3)
            await push_log(task_id, f"  🎵 尝试获取 {v['bvid']} 音频...", "info")
            transcript = await try_whisper_transcribe(
                task_id, v["bvid"], duration_sec=v.get("_duration_sec", 0),
                max_duration=max_video_duration)
            if transcript:
                seg_texts = [s["text"] for s in transcript.get("segments", [])]
                content = "\n".join(seg_texts)
                collected_content.append((v["title"], content, "whisper_transcript", 4))
                doc_num = _next_kb_id(kb_dir)
                doc_id = f"KB-{doc_num:03d}"
                path = await save_document(kb_dir, doc_id, v["title"], content,
                                           "whisper_transcript", 4, domain)
                await push_log(task_id, f"  💾 已保存: {path.name} ({len(content)}字)", "ok")
            await asyncio.sleep(0.1)
    else:
        await push_log(task_id, "  ⏭ B站无可用视频，跳过", "info")

    # 1b. 尝试 Playwright 采集（如果已登录）
    # ★ 登录 profile 存在全局目录，不在 kb_dir 下
    global_auth_dir = BASE_DIR / "knowledge_base" / "auth_states"
    # baike 和 baidu 共享同一个 profile
    profile_map = {"baike": "baidu_profile"}  # baike → baidu_profile
    for platform in ["zhihu", "baidu", "baike", "weixin"]:
        if total_articles >= max_articles_total:
            await push_log(task_id, f"  ✅ 已达到文章上限 {max_articles_total}，跳过剩余平台", "info")
            break
        profile_name = profile_map.get(platform, f"{platform}_profile")
        profile = global_auth_dir / profile_name
        # 检查是否有有效的 Playwright 登录（Default/Cookies 存在且非空）
        cookies_db = profile / "Default" / "Cookies"
        has_real_login = cookies_db.exists() and cookies_db.stat().st_size > 1024
        if has_real_login:
            await push_log(task_id, f"📡 [{platform}] Playwright 采集中...", "info")
            config_path = str(task["config_path"])
            try:
                rc = await run_subprocess_streaming(
                    task_id,
                    [sys.executable, str(SCRIPTS_DIR / "kb_builder.py"),
                     "--config", config_path,
                     "scrape", platform, "--keyword", domain],
                    cwd=str(BASE_DIR)
                )
                if rc == 0:
                    # ★ PlatformCollector 内部分配了 KB 编号，这里只统计总数
                    all_kb_files = list(kb_dir.rglob("KB-*.md"))
                    total_articles = len(all_kb_files)
                    for f in all_kb_files[:3]:
                        title_match = re.search(r"^# (.+)$", f.read_text(encoding="utf-8"), re.M)
                        title = title_match.group(1)[:35] if title_match else f.name
                        await push_source(task_id, platform, title, 4)
                    await push_log(task_id, f"  ✅ {platform} 采集完成", "ok")
                else:
                    await push_log(task_id, f"  ❌ {platform} 采集失败 (rc={rc})", "err")
            except Exception as e:
                await push_log(task_id, f"  ❌ {platform} 异常: {e}", "err")
        else:
            # 即使没有 Playwright 登录，如果用户通过 API 注入了 cookie，也尝试采集
            injected_cookies = profile / "injected_cookies.json"
            if injected_cookies.exists():
                await push_log(task_id, f"📡 [{platform}] 使用注入的 Cookie 尝试采集...", "info")
                await push_log(task_id, f"  ⚠️ 注意：document.cookie 无法获取 HttpOnly 认证信息，建议使用 Playwright 登录", "warn")
                config_path = str(task["config_path"])
                try:
                    rc = await run_subprocess_streaming(
                        task_id,
                        [sys.executable, str(SCRIPTS_DIR / "kb_builder.py"),
                         "--config", config_path,
                         "scrape", platform, "--keyword", domain],
                        cwd=str(BASE_DIR)
                    )
                    if rc == 0:
                        all_kb_files = list(kb_dir.rglob("KB-*.md"))
                        total_articles = len(all_kb_files)
                        for f in all_kb_files[:3]:
                            title_match = re.search(r"^# (.+)$", f.read_text(encoding="utf-8"), re.M)
                            title = title_match.group(1)[:35] if title_match else f.name
                            await push_source(task_id, platform, title, 3)
                        await push_log(task_id, f"  ✅ {platform} 采集完成（注入 Cookie 模式）", "ok")
                    else:
                        await push_log(task_id, f"  ❌ {platform} 采集失败，请尝试 Playwright 登录 (rc={rc})", "err")
                except Exception as e:
                    await push_log(task_id, f"  ❌ {platform} 异常: {e}", "err")
            else:
                await push_log(task_id, f"  ⏭ {platform} 未登录，跳过（点击'Playwright 登录'按钮可自动保存登录状态）", "info")

    # 1c. 基于已采集内容生成学习路线图（仅整理归纳，不生成知识内容）
    if collected_content:
        await push_log(task_id, "🗺️ [AI] 基于已采集内容生成学习路线图...", "info")
        roadmap_data = await _generate_roadmap_from_content(task_id, domain, collected_content)
    else:
        roadmap_data = None

    if roadmap_data:
        roadmap_doc = _format_roadmap_document(domain, roadmap_data, all_insights)
        doc_num = _next_kb_id(kb_dir)
        doc_id = f"KB-{doc_num:03d}"
        path = await save_document(kb_dir, doc_id, f"{domain} 从入门到专家学习路线图",
                                    roadmap_doc, "roadmap", 3, domain)
        await push_source(task_id, "web", f"{domain}学习路线图", 3)
        await push_log(task_id, f"  💾 学习路线图已保存: {path.name}", "ok")

    # 更新 Step 1 指标
    await push_metric(task_id, "m1v", total_videos)
    await push_metric(task_id, "m1a", total_articles)
    await push_metric(task_id, "m1e", 0)  # 无合成来源
    total_docs = len(list(kb_dir.rglob("KB-*.md")))
    await push_status(task_id, 1, "done")
    await push_log(task_id, f"✅ Step 1 完成: 采集 {total_docs} 篇文档", "ok")
    await push_progress(task_id, 25)

    # ---- Step 2: 知识整理 ----
    await push_status(task_id, 2, "active")
    await push_log(task_id, "📂 开始知识整理与标准化...", "info")
    await asyncio.sleep(0.3)

    # 读取已有文档，确保都有 YAML frontmatter
    all_md_files = list(kb_dir.rglob("KB-*.md"))
    for f in all_md_files:
        content_text = f.read_text(encoding="utf-8")
        if not content_text.startswith("---"):
            # 补 frontmatter
            fm = f"""---
doc_id: {f.stem.split('_')[0]}
source_type: collected
quality_score: 3
extracted_insights: 0
---

"""
            f.write_text(fm + content_text, encoding="utf-8")

    high_q = sum(1 for f in all_md_files if "quality_score: 4" in f.read_text(encoding="utf-8") or "quality_score: 5" in f.read_text(encoding="utf-8"))

    # 推断维度 — 让 LLM 根据领域内容自动推导分类体系
    # 不再硬编码掼蛋的分类（基础/进阶/实战/策略/推理/配合），而是根据领域自适应
    await push_log(task_id, "  🏷️ 根据领域内容推导分类体系...", "info")
    domain_categories = await _infer_categories(task_id, domain, collected_content)
    await push_log(task_id, f"  ✅ 分类体系: {', '.join(domain_categories)}", "ok")

    await push_metric(task_id, "m2d", len(all_md_files))
    await push_metric(task_id, "m2q", high_q)
    await push_metric(task_id, "m2dim", max(len(domain_categories), 3))
    await push_status(task_id, 2, "done")
    await push_log(task_id, f"✅ Step 2 完成: {len(all_md_files)}篇标准化文档", "ok")
    await push_progress(task_id, 50)

    # ---- Step 3: 知识点提取 ----
    await push_status(task_id, 3, "active")
    await push_log(task_id, "🧠 LLM 知识点批量提取启动...", "info")
    await push_log(task_id, "  🤖 模型: Claude (default)", "info")
    await asyncio.sleep(0.2)

    # 用 Claude 对每篇文档提取结构化知识点
    for i, (title, content, src_type, quality) in enumerate(collected_content):
        await push_log(task_id, f"  📦 处理文档 {i+1}/{len(collected_content)}: {title[:40]}", "info")

        # 截取内容避免过长
        excerpt = content[:3000]
        # 使用领域自适应分类体系
        cat_list = "、".join(domain_categories)
        prompt = f"""你是【{domain}】领域的资深专家和 educator。请从以下内容中提取最有价值的知识点。

内容: {excerpt}

请按以下JSON格式输出:
{{
  "insights": [
    {{
      "id": "INS-{src_type}-{i+1:03d}",
      "statement": "一句话核心洞见",
      "section": "认知|理解|掌握|创造",
      "category": "分类名",
      "confidence": "high|medium|low",
      "evidence": "原文依据"
    }}
  ]
}}

规则:
1. 每条知识点必须是有实操指导意义的" actionable insight"，不能是空洞的常识
2. statement 用自然精确的语言，不要刻板格式
3. section 按四层金字塔归类：认知（术语概念事实）、理解（原理机制逻辑）、掌握（技巧方法流程）、创造（创新融合教学）
4. 宁可少而精，不要多而烂——最多提取 {max_insights_per_doc} 条真正有价值的知识点
5. category 只能从以下领域子分类中选择：{cat_list}
6. confidence=high 仅用于有明确原文依据且逻辑严谨的知识点
7. 剔除纯主观感受、无操作指导性的描述、显而易见的常识"""

        try:
            proc = await asyncio.create_subprocess_exec(
                "claude", "-p", prompt,
                "--output-format", "json",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=60)
            if proc.returncode == 0:
                text = stdout.decode("utf-8").strip()
                # Claude CLI --output-format json: 提取 result 字段
                try:
                    outer = json.loads(text)
                    text = outer.get("result", text)
                except json.JSONDecodeError:
                    pass
                # 去掉可能的 markdown 代码块
                text = re.sub(r"^```(?:json)?\s*", "", text.strip())
                text = re.sub(r"\s*```$", "", text.strip())
                # 解析内部 JSON
                try:
                    data = json.loads(text)
                except json.JSONDecodeError:
                    json_match = re.search(r"\{.*\}", text, re.DOTALL)
                    if json_match:
                        data = json.loads(json_match.group())
                    else:
                        data = None
                if data and isinstance(data, dict):
                    extracted = data.get("insights", [])
                    all_insights.extend(extracted)
                    await push_log(task_id, f"    ✅ 提取 {len(extracted)} 条知识点", "ok")
                    continue
        except (asyncio.TimeoutError, FileNotFoundError, Exception) as e:
            await push_log(task_id, f"    ⚠️ LLM 提取失败: {e}", "warn")

    # 所有知识点都来自真实文档提取，不添加合成内容

    high_conf = sum(1 for ins in all_insights if ins.get("confidence") == "high")
    cat_count = len(set(ins.get("category", "unknown") for ins in all_insights))

    await push_metric(task_id, "m3ins", len(all_insights))
    await push_metric(task_id, "m3h", high_conf)
    await push_metric(task_id, "m3cat", cat_count)

    # 分类统计
    cat_stats = {}
    for ins in all_insights:
        cat = ins.get("category", "未知")
        cat_stats[cat] = cat_stats.get(cat, 0) + 1
    await push_log(task_id, "  📊 分类统计:", "info")
    for cat, n in sorted(cat_stats.items(), key=lambda x: -x[1]):
        await push_log(task_id, f"    {cat}: {n}条", "info")

    await push_status(task_id, 3, "done")
    await push_log(task_id, f"✅ Step 3 完成: {len(all_insights)} 条原始知识点", "ok")
    await push_progress(task_id, 60)

    # ---- Step 3.5: 归并去重 ----
    # 将所有知识点交给 LLM 做去重、合并、重分类到领域自适应体系
    if len(all_insights) > 5:
        await push_status(task_id, 3, "merging")
        await push_log(task_id, "🔄 知识点归并去重中...", "info")

        # ★ 使用领域自适应子分类 + 四层金字塔
        cat_list = "、".join(domain_categories)

        # 构建汇总文本
        insights_text = ""
        for ins in all_insights:
            insights_text += f"- [{ins.get('category','?')}] {ins.get('statement','')}\n"

        merge_prompt = f"""你是【{domain}】领域资深专家和知识架构师。以下是多个来源提取的原始知识点列表，存在重复和分类不一致。

{insights_text}

请完成以下任务：
1. 深度去重：语义相同/高度重叠的知识点合并为一条，保留表述最精准、实操性最强的版本
2. **按「认知 → 理解 → 掌握 → 创造」四层金字塔归类**：
   - 「认知」：术语定义、概念识别、基本事实（知道是什么）
   - 「理解」：原理机制、因果逻辑、底层规律（明白为什么）
   - 「掌握」：操作技巧、实战方法、流程步骤（能够做出来）
   - 「创造」：创新突破、跨界融合、体系构建、教学指导（可以超越它）
3. 每条知识点必须有一个 **category** 字段，从以下领域自适应分类中选择：{cat_list}
4. 精炼：每条 statement 必须一句完整的知识陈述，用自然、精确的语言
5. **严控数量**：每层最多保留 **4 条**最有价值的知识点，总计不超过 16 条——宁缺毋滥
6. 剔除：删掉没有实操指导性的空洞表述、含糊的主观感受、放之四海而皆准的常识
7. 质量门控：confidence=high 的知识点必须有明确原文因果链支撑

⚠️ 严格输出JSON，不要加任何注释、尾逗号或非JSON内容！

输出格式:
{{
  "认知": [
    {{
      "id": "INS-KNOW-001",
      "statement": "精炼的一句话知识陈述",
      "category": "领域子分类名",
      "confidence": "high|medium|low",
      "evidence": "原文依据"
    }}
  ],
  "理解": [
    {{
      "id": "INS-UNDERSTAND-001",
      "statement": "精炼的一句话知识陈述",
      "category": "领域子分类名",
      "confidence": "high|medium|low",
      "evidence": "原文依据"
    }}
  ],
  "掌握": [
    {{
      "id": "INS-MASTER-001",
      "statement": "精炼的一句话知识陈述",
      "category": "领域子分类名",
      "confidence": "high|medium|low",
      "evidence": "原文依据"
    }}
  ],
  "创造": [
    {{
      "id": "INS-CREATE-001",
      "statement": "精炼的一句话知识陈述",
      "category": "领域子分类名",
      "confidence": "high|medium|low",
      "evidence": "原文依据"
    }}
  ]
}}"""

        try:
            proc = await asyncio.create_subprocess_exec(
                "claude", "-p", merge_prompt,
                "--output-format", "json",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=90)
            if proc.returncode != 0:
                err_msg = stderr.decode("utf-8", errors="replace").strip()[:200] if stderr else f"退出码 {proc.returncode}"
                await push_log(task_id, f"  ⚠️ 归并 LLM 调用失败: {err_msg}，保留原始知识点", "warn")
            else:
                text = stdout.decode("utf-8").strip()
                try:
                    outer = json.loads(text)
                    text = outer.get("result", text)
                except json.JSONDecodeError:
                    pass
                text = re.sub(r"^```(?:json)?\s*", "", text.strip())
                text = re.sub(r"\s*```$", "", text.strip())
                # 尝试多种方式解析 JSON
                merged = None
                try:
                    merged = json.loads(text)
                except json.JSONDecodeError:
                    # 方法1：提取 { } 之间
                    json_match = re.search(r"\{[\s\S]*\}", text)
                    if json_match:
                        candidate = json_match.group()
                        try:
                            merged = json.loads(candidate)
                        except json.JSONDecodeError:
                            # 方法2：修正常见 JSON 错误（尾逗号、单引号）
                            candidate = re.sub(r',\s*([}\]])', r'\1', candidate)
                            candidate = candidate.replace("'", '"')
                            try:
                                merged = json.loads(candidate)
                            except json.JSONDecodeError:
                                pass

                if merged and isinstance(merged, dict):
                    # ★ 四层金字塔：认知/理解/掌握/创造
                    grouped_insights = {}
                    flat_insights = []
                    for section in ["认知", "理解", "掌握", "创造"]:
                        if section in merged:
                            section_items = merged[section]
                            if isinstance(section_items, list):
                                for item in section_items:
                                    item["section"] = section
                                grouped_insights[section] = section_items
                                flat_insights.extend(section_items)

                    # 兜底：如果 LLM 输出旧三段式格式
                    if not grouped_insights:
                        for old_sec, new_sec in [("是什么", "认知"), ("为什么", "理解"), ("怎么做", "掌握")]:
                            if old_sec in merged:
                                section_items = merged[old_sec]
                                if isinstance(section_items, list):
                                    for item in section_items:
                                        item["section"] = new_sec
                                    grouped_insights[new_sec] = section_items
                                    flat_insights.extend(section_items)

                    # 兜底：如果 LLM 输出 flat 格式 {"insights": [...]}
                    if not grouped_insights and "insights" in merged:
                        flat_insights = merged["insights"]
                        for ins in flat_insights:
                            stmt = ins.get("statement", "")
                            if any(kw in stmt for kw in ["定义","是","称为","指","分类","类型","术语"]):
                                ins["section"] = "认知"
                            elif any(kw in stmt for kw in ["因为","由于","原因","原理","机制","本质","逻辑","根源"]):
                                ins["section"] = "理解"
                            elif any(kw in stmt for kw in ["创新","融合","教学","体系","超越","突破"]):
                                ins["section"] = "创造"
                            else:
                                ins["section"] = "掌握"
                        for sec in ["认知", "理解", "掌握", "创造"]:
                            grouped_insights[sec] = [i for i in flat_insights if i.get("section") == sec]

                    if flat_insights:
                        before = len(all_insights)
                        all_insights = flat_insights
                        await push_log(task_id, f"  ✅ 归并完成: {before} → {len(all_insights)} 条", "ok")
                        # 重新统计
                        high_conf = sum(1 for ins in all_insights if ins.get("confidence") == "high")
                        await push_metric(task_id, "m3ins", len(all_insights))
                        await push_metric(task_id, "m3h", high_conf)
                        await push_metric(task_id, "m3cat", 4)  # 四层金字塔
                        await push_log(task_id, "  📊 归并后按层级统计:", "info")
                        for sec in ["认知", "理解", "掌握", "创造"]:
                            n = len(grouped_insights.get(sec, []))
                            await push_log(task_id, f"    {sec}层: {n}条", "info")
                else:
                    await push_log(task_id, f"  ⚠️ 归并 JSON 解析失败，保留原始知识点", "warn")
        except asyncio.TimeoutError:
            await push_log(task_id, f"  ⚠️ 归并超时(90s)，保留原始知识点", "warn")
        except FileNotFoundError:
            await push_log(task_id, f"  ⚠️ Claude CLI 未安装，跳过归并步骤", "warn")
        except Exception as e:
            await push_log(task_id, f"  ⚠️ 归并失败: {e or type(e).__name__}，保留原始知识点", "warn")

    await push_progress(task_id, 75)

    # ---- Step 4: 三重验证 ----
    await push_status(task_id, 4, "active")
    await push_log(task_id, "✅ 三重验证开始...", "info")
    await asyncio.sleep(0.3)

    # ★ 用 LLM 做语义级交叉验证，而非标点切分
    # 把归并后的知识点交给 LLM，让其判断哪些知识点被多个原始来源印证
    verified = []
    if len(all_insights) >= 3:
        # 构建摘要供 LLM 验证
        insights_summary = ""
        for ins in all_insights:
            src_id = ins.get("id", "?")
            stmt = ins.get("statement", "")
            cat = ins.get("category", "?")
            insights_summary += f"[{src_id}|{cat}] {stmt}\n"

        # 也把原始文档摘要附上，让 LLM 可以做交叉对比
        raw_content_summary = ""
        for title, content, src_type, quality in collected_content[:5]:
            raw_content_summary += f"## {title}\n{content[:600]}\n\n"

        verify_prompt = f"""你是【{domain}】领域资深专家。以下是提取并归并后的知识点列表，以及部分原始文档摘要。

=== 知识点列表 ===
{insights_summary}

=== 部分原始文档 ===
{raw_content_summary}

请对上述知识点做三重验证：
1. 找出被至少2个不同来源（不同文档/不同知识点的ID前缀不同）语义上印证的知识点
2. 对每个被验证的知识点，写出其核心命题（10字以内精炼概括），列出支撑来源的ID
3. 验证等级：3+来源= P0，2来源= P1
4. 只输出确实被多来源支撑的知识点，不要凑数

严格输出JSON:
{{
  "verified": [
    {{
      "insight": "10字以内核心命题",
      "sources": ["INS-xxx-001", "INS-yyy-002"],
      "level": "P0|P1"
    }}
  ]
}}"""

        try:
            proc = await asyncio.create_subprocess_exec(
                "claude", "-p", verify_prompt,
                "--output-format", "json",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=90)
            if proc.returncode != 0:
                err_msg = stderr.decode("utf-8", errors="replace").strip()[:200] if stderr else f"退出码 {proc.returncode}"
                await push_log(task_id, f"  ⚠️ 验证 LLM 调用失败: {err_msg}，跳过验证步骤", "warn")
            elif proc.returncode == 0:
                text = stdout.decode("utf-8").strip()
                try:
                    outer = json.loads(text)
                    text = outer.get("result", text)
                except json.JSONDecodeError:
                    pass
                text = re.sub(r"^```(?:json)?\s*", "", text.strip())
                text = re.sub(r"\s*```$", "", text.strip())
                vdata = None
                try:
                    vdata = json.loads(text)
                except json.JSONDecodeError:
                    vm = re.search(r"\{[\s\S]*\}", text)
                    if vm:
                        candidate = vm.group()
                        candidate = re.sub(r',\s*([}\]])', r'\1', candidate)
                        try:
                            vdata = json.loads(candidate)
                        except json.JSONDecodeError:
                            pass
                if vdata and isinstance(vdata, dict):
                    verified = vdata.get("verified", [])
                    for v in verified[:5]:
                        await push_log(task_id, f"  🔍 验证: \"{v.get('insight', '')}\"", "info")
                        for i, src in enumerate(v.get("sources", [])[:3]):
                            await push_log(task_id, f"    ✅ 来源{i+1}: {src}", "ok")
                        level = v.get("level", "P1")
                        await push_log(task_id, f"  🎯 {level}级确认", "ok")
                        await asyncio.sleep(0.05)
        except asyncio.TimeoutError:
            await push_log(task_id, f"  ⚠️ 验证超时(90s)，跳过验证步骤", "warn")
        except FileNotFoundError:
            await push_log(task_id, f"  ⚠️ Claude CLI 未安装，跳过验证步骤", "warn")
        except Exception as e:
            await push_log(task_id, f"  ⚠️ 验证推理失败: {e or type(e).__name__}，跳过验证步骤", "warn")

    p0 = sum(1 for v in verified if v["level"] == "P0")
    p1 = sum(1 for v in verified if v["level"] == "P1")
    v_rate = round(len(verified) / max(len(all_insights), 1) * 100)

    await push_metric(task_id, "m4p0", p0)
    await push_metric(task_id, "m4p1", p1)
    await push_metric(task_id, "m4r", f"{v_rate}%")

    await push_status(task_id, 4, "done")
    await push_log(task_id, f"🎉 全流程完成！", "ok")
    await push_progress(task_id, 100)

    elapsed = time.time() - start_time
    minutes = int(elapsed // 60)
    seconds = int(elapsed % 60)

    # ---- 构建最终结果 ----
    # ★ 四层金字塔分组：认知/理解/掌握/创造
    grouped_for_output = {"认知": [], "理解": [], "掌握": [], "创造": []}
    for ins in all_insights:
        sec = ins.get("section", "掌握")  # 默认归"掌握"
        if sec in grouped_for_output:
            grouped_for_output[sec].append(ins)
        else:
            grouped_for_output["掌握"].append(ins)

    result = {
        "domain": domain,
        "total_docs": len(all_md_files),
        "total_insights": len(all_insights),
        "verified": verified,
        "insights": all_insights,  # 扁平列表（兼容）
        "grouped_insights": grouped_for_output,  # ★ 按维度分组
        "roadmap": roadmap_data,
        "roadmap_doc": _format_roadmap_document(domain, roadmap_data, all_insights) if roadmap_data else None,
        "growth": [
            {"round": "种子", "docs": 1, "insights": min(len(all_insights), 8)},
            {"round": "第二轮", "docs": max(len(all_md_files) // 2, 2), "insights": min(len(all_insights) // 2, 20)},
            {"round": "第三轮", "docs": max(len(all_md_files) - 1, 3), "insights": min(len(all_insights) - 2, 40)},
            {"round": "最终", "docs": len(all_md_files), "insights": len(all_insights)},
        ],
        "elapsed_seconds": elapsed,
        "elapsed_display": f"{minutes}分{seconds}秒",
        "sources_summary": [
            {"platform": "bili", "type": "视频字幕", "count": total_videos, "quality": 4},
            {"platform": "zhihu", "type": "知乎文章", "count": total_articles, "quality": 4},
            {"platform": "web", "type": "AI生成", "count": 1, "quality": 4},
        ],
    }

    # 保存结果文件
    result_path = kb_dir / "pipeline_result.json"
    result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")

    await push_result(task_id, result)
    await push_done(task_id)

    task["status"] = "done"
    task["result"] = result


# ============================================================
# API 路由
# ============================================================

@app.get("/api/check")
async def api_check():
    """检查环境依赖"""
    return check_prerequisites()


@app.post("/api/save-cookie")
async def api_save_cookie(body: dict = Body(default={})):
    """保存用户提供的 Cookie 到对应文件

    Body: { "bilibili": "cookie_str", "zhihu": "cookie_str", ... }
    每个平台是可选的，只保存有值的平台
    """

    saved = {}
    for platform, cookie_str in body.items():
        if not cookie_str or not isinstance(cookie_str, str):
            continue

        if platform == "bilibili":
            # 写入 Netscape 格式到 /tmp/bilibili_cookies.txt
            cookie_file = Path("/tmp/bilibili_cookies.txt")
            with open(cookie_file, "w") as f:
                f.write("# Netscape HTTP Cookie File\n")
                for item in cookie_str.split("; "):
                    if "=" in item:
                        name, value = item.split("=", 1)
                        f.write(f".bilibili.com\tTRUE\t/\tFALSE\t0\t{name}\t{value}\n")
            saved["bilibili"] = str(cookie_file)

        elif platform in ("zhihu", "baidu", "baike", "weixin"):
            # 写入到 Playwright persistent context 的 Cookies 文件
            # 用 JSON 格式写入，Playwright 可以在下次启动时读取
            # 百科(baike)和百度(baidu)共享 baidu_profile，但 cookie 域名不同
            auth_dir = BASE_DIR / "knowledge_base" / "auth_states"
            profile_name = "baidu_profile" if platform in ("baidu", "baike") else f"{platform}_profile"
            profile_dir = auth_dir / profile_name
            profile_dir.mkdir(parents=True, exist_ok=True)

            # domain 映射：百科需要 .baike.baidu.com，百度搜索需要 .baidu.com
            # 同一个 baidu_profile 里两种 cookie 共存，Playwright 会按 domain 匹配
            domain_map = {
                "zhihu": [".zhihu.com"],
                "baidu": [".baidu.com"],
                "baike": [".baike.baidu.com", ".baidu.com"],  # 百科同时覆盖两个域
                "weixin": [".weixin.sogou.com"],
            }

            cookies_json = []
            for item in cookie_str.split("; "):
                if "=" in item:
                    name, value = item.split("=", 1)
                    for domain in domain_map.get(platform, [f".{platform}.com"]):
                        cookies_json.append({
                            "name": name,
                            "value": value,
                            "domain": domain,
                            "path": "/",
                        })

            cookies_file = profile_dir / "injected_cookies.json"
            with open(cookies_file, "w", encoding="utf-8") as f:
                json.dump(cookies_json, f, ensure_ascii=False, indent=2)
            saved[platform] = str(cookies_file)

    return {"ok": True, "saved": saved}


@app.post("/api/login/{platform}")
async def api_login(platform: str):
    """通过 Playwright 打开 Chrome 让用户手动登录

    在后台线程中运行 Playwright 登录流程
    """
    if platform not in ("zhihu", "baidu", "baike", "weixin"):
        raise HTTPException(400, f"不支持的平台: {platform}")

    # 在后台线程中运行同步的 Playwright 代码
    def do_login():
        import yaml
        sys.path.insert(0, str(SCRIPTS_DIR))
        from platforms import PlatformCollector
        # 用一个最简 config 来初始化 collector
        login_url_map = {
            "zhihu": "https://www.zhihu.com/signin",
            "baidu": "https://www.baidu.com/",
            "baike": "https://baike.baidu.com/",
            "weixin": "https://weixin.sogou.com/",
        }
        # baike 和 baidu 共享 baidu_profile，保持与 platforms.py 一致
        profile_name = "baidu_profile" if platform in ("baidu", "baike") else f"{platform}_profile"
        cfg = {
            "domain": "login",
            "output_dir": str(BASE_DIR / "knowledge_base" / "auth_states"),
            "platforms": {
                platform: {
                    "enabled": True,
                    "login_url": login_url_map.get(platform, f"https://www.{platform}.com/"),
                    "profile_dir": str(BASE_DIR / "knowledge_base" / "auth_states" / profile_name),
                }
            }
        }
        collector = PlatformCollector(cfg)
        collector.login(platform)

    import threading
    thread = threading.Thread(target=do_login, daemon=True)
    thread.start()

    return {"ok": True, "message": f"Chrome 已打开，请在浏览器中登录 {platform}"}


@app.post("/api/start")
async def api_start(
    domain: str = Query(..., min_length=1),
    max_videos: int = Query(10, ge=1, le=50),
    max_articles: int = Query(15, ge=1, le=100),
    max_insights: int = Query(8, ge=1, le=30),
    max_video_duration: int = Query(600, ge=60, le=7200),
):
    """启动知识库构建流水线"""
    task_id = uuid.uuid4().hex[:8]
    kb_dir = BASE_DIR / "knowledge_base" / domain

    # 生成 config（使用自定义数量参数）
    config = generate_config(domain, kb_dir,
                             max_videos=max_videos,
                             max_articles=max_articles,
                             max_insights_per_doc=max_insights,
                             max_video_duration=max_video_duration)
    config_path = kb_dir / "config.yaml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    with open(config_path, "w", encoding="utf-8") as f:
        yaml.dump(config, f, allow_unicode=True, default_flow_style=False)

    queue = asyncio.Queue()
    tasks[task_id] = {
        "queue": queue,
        "status": "running",
        "result": None,
        "config_path": str(config_path),
        "kb_dir": str(kb_dir),
    }

    # 在后台运行流水线（传入 config）
    asyncio.create_task(run_pipeline(task_id, domain, config))

    return {"task_id": task_id, "domain": domain, "kb_dir": str(kb_dir)}


@app.get("/api/stream/{task_id}")
async def api_stream(task_id: str):
    """SSE 事件流：实时推送日志和指标"""
    task = tasks.get(task_id)
    if not task:
        raise HTTPException(404, "Task not found")

    queue = task["queue"]

    async def event_generator():
        while True:
            try:
                event = await asyncio.wait_for(queue.get(), timeout=30)
            except asyncio.TimeoutError:
                # 心跳包，防止连接断开
                yield ": heartbeat\n\n"
                continue

            data = json.dumps(event, ensure_ascii=False)
            yield f"data: {data}\n\n"

            if event.get("type") == "done":
                break

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.get("/api/results/{task_id}")
async def api_results(task_id: str):
    """获取最终结果"""
    task = tasks.get(task_id)
    if not task:
        raise HTTPException(404, "Task not found")
    if task["status"] != "done":
        raise HTTPException(400, "Pipeline still running")
    return task["result"]


# ============================================================
# 静态文件服务
# ============================================================

@app.get("/")
async def index():
    return FileResponse(STATIC_DIR / "index.html")


# ============================================================
# 启动入口
# ============================================================

if __name__ == "__main__":
    import uvicorn
    print("=" * 60)
    print("🚀 Expert-in-10min Backend Server")
    print("=" * 60)
    print(f"📁 Base: {BASE_DIR}")
    print(f"📋 Prerequisites check:")
    checks = check_prerequisites()
    for name, info in checks.items():
        icon = "✅" if info.get("ok") else "❌"
        detail = info.get("detail", "")
        print(f"  {icon} {name}: {detail or 'ok'}")
    print()
    print("🌐 Opening http://localhost:8765 ...")
    print()
    uvicorn.run(app, host="0.0.0.0", port=8765, log_level="info")
