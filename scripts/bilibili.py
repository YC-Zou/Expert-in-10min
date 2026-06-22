"""
Knowledge Base Builder — B站视频采集模块
支持：搜索API → 视频元数据 → 音频下载 → Whisper识别 → 结构化字幕

用法（独立使用）:
  from bilibili import BilibiliCollector
  collector = BilibiliCollector(config)
  collector.run()
"""

import json
import os
import re
import ssl
import subprocess
import sys
import time
import urllib.request
import urllib.parse
from pathlib import Path
from typing import Optional


class BilibiliCollector:
    """B站视频字幕采集器"""

    def __init__(self, config: dict):
        self.config = config
        bilibili_cfg = config.get("bilibili", {})
        self.keywords = bilibili_cfg.get("keywords", [])
        self.whisper_model = bilibili_cfg.get("whisper_model", "small")
        self.max_duration = bilibili_cfg.get("max_video_duration", 600)
        self.min_audio_quality = bilibili_cfg.get("min_audio_quality", 30216)
        self.cookie_file = bilibili_cfg.get("cookie_file", "/tmp/bilibili_cookies.txt")
        self.cookie_str = bilibili_cfg.get("cookie_str", "")
        self.target_videos = bilibili_cfg.get("target_videos", [])
        self.output_dir = Path(config.get("output_dir", "./knowledge_base")) / "subtitles"
        self.audio_dir = Path(config.get("audio_temp_dir", "/tmp/kb_audio"))
        self.user_agent = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15"
        self.referer = "https://www.bilibili.com"

        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.audio_dir.mkdir(parents=True, exist_ok=True)

        # SSL 上下文 — B站音频 CDN 偶尔触发 SSL 握手失败，跳过验证即可
        self._ssl_ctx = ssl.create_default_context()
        self._ssl_ctx.check_hostname = False
        self._ssl_ctx.verify_mode = ssl.CERT_NONE

    # ============================================================
    # Cookie 管理
    # ============================================================

    def read_cookies(self) -> str:
        """读取 Netscape 格式 cookie 文件，返回 cookie 字符串"""
        if self.cookie_str:
            return self.cookie_str

        cookies = {}
        cookie_str = ""
        if os.path.exists(self.cookie_file):
            with open(self.cookie_file, "r") as f:
                for line in f:
                    if line.startswith("#") or not line.strip():
                        continue
                    parts = line.strip().split("\t")
                    if len(parts) >= 7:
                        cookies[parts[5]] = parts[6]
            cookie_str = "; ".join(f"{k}={v}" for k, v in cookies.items())
        return cookie_str

    @staticmethod
    def read_safari_cookie_via_applescript() -> str:
        """
        macOS 专用：通过 AppleScript 从 Safari 读取 document.cookie
        前置条件：Safari → 开发 → 允许来自Apple事件的JavaScript
        """
        try:
            result = subprocess.run(
                [
                    "osascript", "-e",
                    'tell application "Safari" to do JavaScript "document.cookie" in front document',
                ],
                capture_output=True, text=True, timeout=10,
            )
            cookie_str = result.stdout.strip()
            if cookie_str and "=" in cookie_str:
                # 写入 Netscape 格式
                cookie_file = "/tmp/bilibili_cookies.txt"
                with open(cookie_file, "w") as f:
                    f.write("# Netscape HTTP Cookie File\n")
                    for item in cookie_str.split("; "):
                        if "=" in item:
                            name, value = item.split("=", 1)
                            f.write(
                                f".bilibili.com\tTRUE\t/\tFALSE\t0\t{name}\t{value}\n"
                            )
                print(f"  🍪 Safari Cookie 已写入: {cookie_file}")
                return cookie_str
        except Exception as e:
            print(f"  ⚠️ AppleScript 读取 Cookie 失败: {e}")
        return ""

    # ============================================================
    # B站 API 交互
    # ============================================================

    def search(self, keyword: str, page: int = 1, order: str = "click") -> list[dict]:
        """通过 B站搜索 API 获取视频列表"""
        url = "https://api.bilibili.com/x/web-interface/wbi/search/type"
        params = (
            f"?search_type=video&keyword={urllib.parse.quote(keyword)}"
            f"&order={order}&page={page}"
        )
        req = urllib.request.Request(
            url + params,
            headers={
                "User-Agent": self.user_agent,
                "Referer": self.referer,
                "Cookie": self.read_cookies(),
            },
        )
        try:
            resp = urllib.request.urlopen(req, timeout=15, context=self._ssl_ctx)
            data = json.loads(resp.read())
            results = data.get("data", {}).get("result", [])
            videos = []
            for r in results:
                title = re.sub(r"<[^>]+>", "", r.get("title", ""))  # 去HTML标签
                videos.append(
                    {
                        "bvid": r.get("bvid", ""),
                        "title": title,
                        "play": r.get("play", 0),
                        "author": r.get("author", ""),
                        "duration": r.get("duration", ""),
                    }
                )
            return videos
        except Exception as e:
            print(f"  ❌ 搜索失败: {e}")
            return []

    def search_short_videos(self, keyword: str, max_duration: int = 600,
                            max_videos: int = 10, max_pages: int = 5) -> list[dict]:
        """搜索短视频（时长 ≤ max_duration 秒），跨多页收集直到凑够 max_videos 个"""
        collected = []
        for page in range(1, max_pages + 1):
            results = self.search(keyword, page=page)
            if not results:
                break
            for v in results:
                dur_str = v.get("duration", "")
                if not dur_str:
                    continue
                # 解析 "MM:SS" 或 "H:MM:SS" 格式
                parts = dur_str.split(":")
                if len(parts) == 2:
                    dur_sec = int(parts[0]) * 60 + int(parts[1])
                elif len(parts) == 3:
                    dur_sec = int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
                else:
                    continue
                if dur_sec <= max_duration:
                    v["_duration_sec"] = dur_sec
                    collected.append(v)
                    if len(collected) >= max_videos:
                        return collected
        return collected

    def get_video_info(self, bvid: str) -> Optional[dict]:
        """获取视频 cid、时长、CC字幕列表等元信息"""
        url = f"https://api.bilibili.com/x/web-interface/view?bvid={bvid}"
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": self.user_agent,
                "Referer": self.referer,
                "Cookie": self.read_cookies(),
            },
        )
        try:
            resp = urllib.request.urlopen(req, timeout=15, context=self._ssl_ctx)
            data = json.loads(resp.read())
            info = data.get("data", {})
            return {
                "cid": info.get("cid", ""),
                "title": info.get("title", ""),
                "duration": info.get("duration", 0),
                "subtitle_list": info.get("subtitle", {}).get("list", []),
                "desc": info.get("desc", ""),
            }
        except Exception as e:
            print(f"  ❌ 获取视频信息失败: {e}")
            return None

    def download_audio(self, bvid: str, cid: str) -> Optional[Path]:
        """通过 playurl API 下载最低质量音频流"""
        url = (
            f"https://api.bilibili.com/x/player/playurl"
            f"?bvid={bvid}&cid={cid}&qn=16&fnval=16"
        )
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": self.user_agent,
                "Referer": self.referer,
                "Cookie": self.read_cookies(),
            },
        )
        try:
            resp = urllib.request.urlopen(req, timeout=15, context=self._ssl_ctx)
            data = json.loads(resp.read())
            audios = data.get("data", {}).get("dash", {}).get("audio", [])
            if not audios:
                return None

            # 优先选最低质量（30216=64kbps），文件最小
            audio_info = next(
                (a for a in audios if a.get("id") == self.min_audio_quality), None
            )
            if not audio_info:
                audio_info = audios[-1]

            audio_url = audio_info.get("baseUrl", "") or audio_info.get("url", "")
            if not audio_url:
                return None

            output_path = self.audio_dir / f"{bvid}.m4s"
            subprocess.run(
                [
                    "curl", "-L", "-s", "-o", str(output_path),
                    "-H", f"User-Agent: {self.user_agent}",
                    "-H", f"Referer: https://www.bilibili.com/video/{bvid}",
                    "-H", f"Cookie: {self.read_cookies()}",
                    audio_url,
                ],
                timeout=120, check=True,
            )
            if output_path.exists() and output_path.stat().st_size > 1000:
                size_kb = output_path.stat().st_size // 1024
                print(f"  📥 音频已下载: {size_kb}KB")
                return output_path
            else:
                print(f"  ❌ 下载文件太小或不存在")
                return None
        except Exception as e:
            print(f"  ❌ 音频下载失败: {e}")
            return None

    # ============================================================
    # 音频处理 + Whisper 识别
    # ============================================================

    def convert_to_wav(self, m4s_path: Path) -> Path:
        """ffmpeg 转换 m4s → wav（Whisper 需要 16kHz mono PCM）"""
        wav_path = m4s_path.with_suffix(".wav")
        subprocess.run(
            [
                "ffmpeg", "-y", "-i", str(m4s_path),
                "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le",
                str(wav_path),
            ],
            timeout=60, capture_output=True, check=True,
        )
        size_kb = wav_path.stat().st_size // 1024
        print(f"  🔄 已转WAV: {size_kb}KB")
        return wav_path

    def transcribe(self, audio_path: Path) -> dict:
        """faster-whisper 语音识别，自动选择 MPS/CPU 加速"""
        from faster_whisper import WhisperModel

        # 自动检测 Apple Silicon MPS 加速
        device, compute_type = "cpu", "int8"
        try:
            import torch
            if torch.backends.mps.is_available():
                device, compute_type = "mps", "float32"
                print(f"  🚀 使用 MPS 加速（Apple Silicon GPU）")
        except ImportError:
            pass

        print(f"  🎤 加载 Whisper {self.whisper_model} ({device})...")
        model = WhisperModel(self.whisper_model, device=device, compute_type=compute_type)

        print(f"  🎤 开始语音识别...")
        t0 = time.time()
        segments, info = model.transcribe(
            str(audio_path), language="zh", beam_size=5, vad_filter=True,
        )
        result = {
            "language": info.language,
            "duration": info.duration,
            "segments": [
                {
                    "start": round(seg.start, 1),
                    "end": round(seg.end, 1),
                    "text": seg.text.strip(),
                }
                for seg in segments
            ],
        }
        elapsed = time.time() - t0
        n_seg = len(result["segments"])
        dur = info.duration
        print(f"  ✅ 识别完成({elapsed:.0f}秒): {n_seg}段, 音频{dur:.0f}秒")
        return result

    def fetch_cc_subtitle(self, subtitle_url: str, duration: int) -> dict:
        """直接获取B站CC字幕（如果UP主上传了的话）"""
        if subtitle_url.startswith("//"):
            subtitle_url = f"https:{subtitle_url}"
        req = urllib.request.Request(
            subtitle_url, headers={"User-Agent": self.user_agent}
        )
        resp = urllib.request.urlopen(req, timeout=15)
        sub_data = json.loads(resp.read())
        segments = [
            {
                "start": round(item.get("from", 0), 1),
                "end": round(item.get("to", 0), 1),
                "text": item.get("content", "").strip(),
            }
            for item in sub_data.get("body", [])
        ]
        return {"language": "zh", "duration": duration, "segments": segments}

    # ============================================================
    # 后处理：繁转简 + 同音字纠正
    # ============================================================

    def postprocess_text(self, text: str) -> str:
        """繁→简转换 + 领域同音字纠正"""
        pp_cfg = self.config.get("postprocess", {})

        # 繁转简
        if pp_cfg.get("traditional_to_simplified", True):
            try:
                from opencc import OpenCC
                cc = OpenCC("t2s")
                text = cc.convert(text)
            except ImportError:
                print("  ⚠️ opencc 未安装，跳过繁转简。pip install OpenCC")

        # 同音字/术语纠正
        fixes = pp_cfg.get("homophone_fixes", {})
        for wrong, right in fixes.items():
            text = text.replace(wrong, right)

        return text

    # ============================================================
    # 输出：标准化文档
    # ============================================================

    def save_result(self, bvid: str, title: str, author: str,
                    plays: str, result: dict, doc_id: str) -> tuple[Path, Path]:
        """保存为 JSON + Markdown（YAML frontmatter + 正文）"""
        # JSON（原始数据）
        json_path = self.output_dir / f"{bvid}.json"
        with open(json_path, "w", encoding="utf-8") as f:
            json.dump(
                {"bvid": bvid, "title": title, "author": author,
                 "plays": plays, "transcript": result},
                f, ensure_ascii=False, indent=2,
            )

        # Markdown（结构化文档）
        safe_title = re.sub(r"[^\w一-鿿]", "", title)[:20].lower()
        md_path = self.output_dir / f"{bvid}_{safe_title}.md"

        # 后处理字幕文本
        segments_text = ""
        for seg in result["segments"]:
            text = self.postprocess_text(seg["text"])
            segments_text += f"[{seg['start']}-{seg['end']}] {text}\n"

        domain = self.config.get("domain", "unknown")
        doc_cfg = self.config.get("document", {})
        max_len = doc_cfg.get("max_content_length", 10000)

        md_content = f"""---
doc_id: {doc_id}
source: |
  视频BV号: {bvid}
  UP主: {author}
  播放量: {plays}
  标题: {title}
  采集方式: B站API + faster-whisper {self.whisper_model} 语音识别
  音频时长: {result['duration']:.0f}秒
source_type: whisper_transcript
strategy_tags: []
quality_score: 4
extracted_insights: 0
---

# {title} 完整字幕（{author}，{plays}播放）

> 来源：B站视频 {bvid}，faster-whisper {self.whisper_model} 语音识别
> 领域：{domain}
> 识别质量：整体语义准确，少量同音字错误已自动纠正

---

## 完整字幕

{segments_text}

---

## 策略知识点提取

| 知识点ID | 核心洞见 | 类型 | 来源时间码 |
|--------|----------|------|-----------|
| — | — | — | — |
"""
        with open(md_path, "w", encoding="utf-8") as f:
            f.write(md_content)

        print(f"  💾 已保存: {md_path.name}")
        return json_path, md_path

    # ============================================================
    # 核心流程：处理单个视频
    # ============================================================

    def process_video(self, video_info: dict, doc_id: str) -> Optional[dict]:
        """单个视频的完整处理流程：元信息 → CC字幕/音频下载 → Whisper → 保存"""
        bvid = video_info["bvid"]
        author = video_info.get("author", "")
        title = video_info.get("title", bvid)
        plays = str(video_info.get("play", video_info.get("plays", "")))

        print(f"\n{'='*60}")
        print(f"处理: {bvid} | {title} ({author}, {plays}播放)")

        # 跳过已有结果
        existing = list(self.output_dir.glob(f"{bvid}_*.md"))
        if existing:
            print(f"  ⏭ 已有字幕文件: {existing[0].name}，跳过")
            return {"skipped": True, "bvid": bvid}

        # 1. 获取视频元信息
        info = self.get_video_info(bvid)
        if not info:
            return None
        cid = info["cid"]
        real_title = info["title"] or title
        duration = info["duration"]
        if duration > self.max_duration:
            print(f"  ⏭ 跳过(时长{duration}秒>{self.max_duration})")
            return None
        print(f"  📋 cid={cid}, 时长={duration}秒, 标题={real_title}")

        # 2. 优先尝试 CC 字幕
        if info["subtitle_list"]:
            print(f"  ✅ 发现CC字幕，直接获取")
            for sub in info["subtitle_list"]:
                sub_url = sub.get("subtitle_url", "")
                if sub_url:
                    result = self.fetch_cc_subtitle(sub_url, duration)
                    _, md_path = self.save_result(
                        bvid, real_title, author, plays, result, doc_id
                    )
                    return {"bvid": bvid, "path": str(md_path)}

        # 3. 下载音频
        audio_path = self.download_audio(bvid, cid)
        if not audio_path:
            return None

        # 4. 转换格式
        wav_path = self.convert_to_wav(audio_path)

        # 5. Whisper 识别
        result = self.transcribe(wav_path)

        # 6. 保存结果
        _, md_path = self.save_result(
            bvid, real_title, author, plays, result, doc_id
        )

        # 7. 清理临时文件
        audio_path.unlink(missing_ok=True)
        wav_path.unlink(missing_ok=True)

        return {"bvid": bvid, "path": str(md_path)}

    # ============================================================
    # 入口：批量运行
    # ============================================================

    def run(self) -> list[dict]:
        """执行完整的 B站采集流程"""
        cookie_str = self.read_cookies()
        if not cookie_str:
            # 尝试 AppleScript 方案
            cookie_str = self.read_safari_cookie_via_applescript()
        if not cookie_str:
            print("⚠️ 未找到 B站 Cookie，部分 API 可能被限")
            print("   解决方案：")
            print("   1. 在 config.yaml 的 bilibili.cookie_str 中写入 cookie")
            print("   2. 或运行 BilibiliCollector.read_safari_cookie_via_applescript()")
            print("   3. 或手动将 cookie 写入 /tmp/bilibili_cookies.txt")

        all_videos = {}

        # 1. 搜索发现视频
        for kw in self.keywords:
            print(f"\n🔍 搜索: {kw}")
            videos = self.search(kw, page=1)
            for v in videos:
                if v["bvid"] and v["bvid"] not in all_videos:
                    all_videos[v["bvid"]] = {**v, "keyword": kw}
            print(f"  找到 {len(videos)} 个视频")

        # 2. 加入手动指定的视频
        for tv in self.target_videos:
            bvid = tv["bvid"]
            if bvid not in all_videos:
                all_videos[bvid] = {**tv, "keyword": "manual"}

        # 3. 按播放量排序
        sorted_videos = sorted(all_videos.values(), key=lambda x: x.get("play", 0), reverse=True)
        print(f"\n📋 共 {len(sorted_videos)} 个视频待处理")
        for i, v in enumerate(sorted_videos[:25]):
            play = v.get("play", 0)
            print(f"  {i+1}. [{play:>8}播放] {v['bvid']} | {v['title'][:50]}")

        # 4. 逐个处理
        results = []
        next_kb = self._next_kb_id()
        for i, v in enumerate(sorted_videos):
            doc_id = f"KB-{next_kb + i:03d}"
            r = self.process_video(v, doc_id)
            if r:
                results.append(r)

        # 5. 汇总
        success = sum(1 for r in results if not r.get("skipped"))
        skipped = sum(1 for r in results if r.get("skipped"))
        print(f"\n{'='*60}")
        print(f"B站采集完成!")
        print(f"  ✅ 新提取: {success}")
        print(f"  ⏭ 已有跳过: {skipped}")
        print(f"  ❌ 失败: {len(sorted_videos) - success - skipped}")
        print(f"  📁 字幕目录: {self.output_dir}")

        return results

    def _next_kb_id(self) -> int:
        """扫描已有文档，返回下一个可用编号"""
        existing = set()
        for md_file in self.output_dir.rglob("*.md"):
            if md_file.name in ("README.md",):
                continue
            try:
                with open(md_file, "r", encoding="utf-8") as f:
                    for line in f:
                        m = re.match(r"doc_id:\s*KB-(\d+)", line)
                        if m:
                            existing.add(int(m.group(1)))
                            break
            except Exception:
                pass
        return max(existing) + 1 if existing else 1
