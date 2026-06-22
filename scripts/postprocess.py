"""
Knowledge Base Builder — 后处理模块
功能：繁→简转换、领域同音字纠正、LLM 知识点批量提取

用法（独立使用）:
  from postprocess import PostProcessor
  pp = PostProcessor(config)
  pp.fix_subtitles()                 # 后处理所有字幕
  pp.extract_insights_all()          # LLM 批量提取知识点
"""

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Optional


class PostProcessor:
    """知识库后处理 + 知识点提取"""

    def __init__(self, config: dict):
        self.config = config
        self.domain = config.get("domain", "unknown")
        self.output_dir = Path(config.get("output_dir", "./knowledge_base"))
        self.subtitle_dir = self.output_dir / "subtitles"

        # 繁→简
        self.t2s_enabled = config.get("postprocess", {}).get(
            "traditional_to_simplified", True
        )
        if self.t2s_enabled:
            try:
                from opencc import OpenCC
                self.cc = OpenCC("t2s")
            except ImportError:
                self.cc = None
                print("⚠️ opencc 未安装，跳过繁转简。pip install OpenCC")

        # 同音字字典
        self.fixes = config.get("postprocess", {}).get("homophone_fixes", {})

        # 知识点提取
        ins_cfg = config.get("insights", {})
        self.ins_model = ins_cfg.get("model", "claude-haiku-4-5-20251001")
        self.ins_categories = ins_cfg.get("categories", ["基础", "进阶", "其他"])
        self.ins_prompt_template = ins_cfg.get("prompt_template", "")

    # ============================================================
    # 繁转简 + 同音字纠正
    # ============================================================

    def fix_text(self, text: str) -> str:
        """繁→简 + 领域术语纠正"""
        if self.cc:
            text = self.cc.convert(text)
        for wrong, right in self.fixes.items():
            text = text.replace(wrong, right)
        return text

    def fix_md_file(self, md_path: Path) -> str:
        """处理单个 MD 文件：繁转简 + 同音字纠正"""
        with open(md_path, "r", encoding="utf-8") as f:
            content = f.read()

        # 只转换字幕部分（从 "## 完整字幕" 到 "---" 之间）
        parts = content.split("## 完整字幕\n\n")
        if len(parts) == 2:
            sub_parts = parts[1].split("\n\n---\n\n")
            if len(sub_parts) >= 2:
                subtitle_text = sub_parts[0]
                fixed_subtitle = self.fix_text(subtitle_text)
                new_content = (
                    parts[0]
                    + "## 完整字幕\n\n"
                    + fixed_subtitle
                    + "\n\n---\n\n"
                    + sub_parts[1]
                )
            else:
                new_content = content
        else:
            new_content = content

        with open(md_path, "w", encoding="utf-8") as f:
            f.write(new_content)

        return md_path.name

    def fix_json_file(self, json_path: Path) -> str:
        """处理 JSON 文件：繁转简 + 同音字纠正"""
        with open(json_path, "r", encoding="utf-8") as f:
            data = json.load(f)

        for seg in data.get("transcript", {}).get("segments", []):
            seg["text"] = self.fix_text(seg["text"])
        data["title"] = self.fix_text(data.get("title", ""))

        with open(json_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)

        return json_path.name

    def fix_subtitles(self):
        """批量后处理字幕目录下所有 MD + JSON 文件"""
        print("=" * 60)
        print(f"后处理：繁→简 + 同音字纠正（领域：{self.domain}）")
        print("=" * 60)

        md_files = sorted(self.subtitle_dir.glob("BV*.md"))
        json_files = sorted(self.subtitle_dir.glob("BV*.json"))

        for f in md_files:
            name = self.fix_md_file(f)
            print(f"  ✅ {name}")

        for jf in json_files:
            name = self.fix_json_file(jf)
            print(f"  ✅ {name} (JSON)")

        print(f"\n完成! 共处理 {len(md_files)} MD + {len(json_files)} JSON")

    # ============================================================
    # 知识点提取：从字幕纯文本
    # ============================================================

    def get_subtitle_text(self, md_path: Path) -> str:
        """从 MD 文件中提取字幕纯文本（去掉时间码）"""
        with open(md_path, "r", encoding="utf-8") as f:
            content = f.read()

        match = re.search(
            r"## 完整字幕\s*\n\n(.*?)\n\n---", content, re.DOTALL
        )
        if not match:
            return ""

        raw = match.group(1)
        lines = []
        for line in raw.strip().split("\n"):
            m = re.match(r"\[[\d.]+-[\d.]+\]\s*(.*)", line)
            if m:
                lines.append(self.fix_text(m.group(1)))

        return "\n".join(lines)

    def extract_insights_with_llm(
        self, subtitle_text: str, content_id: str, title: str
    ) -> Optional[list[dict]]:
        """用 Claude CLI 提取知识点"""
        prompt = self.ins_prompt_template.format(
            domain=self.domain,
            content_id=content_id,
            content=subtitle_text,
        )
        if not prompt.strip():
            # 使用默认 prompt
            prompt = f"""你是【{self.domain}】专家。请从以下内容中提取所有有价值的知识点和洞见。

内容: {subtitle_text}

请按以下JSON格式输出:
{{
  "insights": [
    {{
      "id": "INS-{content_id}-001",
      "statement": "一句话知识点",
      "category": "{'|'.join(self.ins_categories)}",
      "confidence": "high|medium|low",
      "evidence": "原文依据"
    }}
  ]
}}

规则:
1. 每条知识点必须有实操价值或可验证
2. 不要常识性陈述
3. 要有操作指导性"""

        result = subprocess.run(
            [
                "claude", "-p", prompt,
                "--output-format", "json",
                "--model", self.ins_model,
            ],
            capture_output=True, text=True, timeout=120,
        )

        if result.returncode != 0:
            print(f"  ❌ Claude 调用失败: {result.stderr[:200]}")
            return None

        try:
            data = json.loads(result.stdout)
            return data.get("insights", [])
        except json.JSONDecodeError:
            # 尝试从输出中提取 JSON
            json_match = re.search(r"\{.*\}", result.stdout, re.DOTALL)
            if json_match:
                try:
                    data = json.loads(json_match.group())
                    return data.get("insights", [])
                except Exception:
                    pass
            print(f"  ❌ JSON 解析失败")
            return None

    # ============================================================
    # 写回知识点到 MD 文件
    # ============================================================

    def update_md_with_insights(
        self, md_path: Path, insights: list[dict]
    ):
        """将提取的知识点写回 MD 文件的知识点表"""
        with open(md_path, "r", encoding="utf-8") as f:
            content = f.read()

        if insights:
            rows = []
            for ins in insights:
                rows.append(
                    f"| {ins.get('id', '?')} | {ins.get('statement', '?')} | "
                    f"{ins.get('category', '?')} | {ins.get('evidence', '')[:50]} |"
                )

            table = (
                "| 知识点ID | 核心洞见 | 类型 | 原文依据 |\n"
                "|----------|----------|------|----------|\n"
                + "\n".join(rows)
            )

            # 更新 extracted_insights 数量
            content = re.sub(
                r"extracted_insights: \d+",
                f"extracted_insights: {len(insights)}",
                content,
            )

            # 替换空的知识点表
            content = re.sub(
                r"\| 知识点ID \| 核心洞见 \| 类型 \| 原文依据 \|.*?(?=\n\n|\Z)",
                table,
                content,
                flags=re.DOTALL,
            )
            # 也匹配知识点ID开头的表
            content = re.sub(
                r"\| 知识点ID \| 核心洞见 \| 类型 \| 原文依据 \|.*?(?=\n\n|\Z)",
                table,
                content,
                flags=re.DOTALL,
            )

        with open(md_path, "w", encoding="utf-8") as f:
            f.write(content)

    # ============================================================
    # 批量知识点提取
    # ============================================================

    def extract_insights_all(self):
        """对字幕目录下所有 MD 文件批量提取知识点"""
        print("=" * 60)
        print(f"知识点 LLM 批量提取（领域：{self.domain}）")
        print(f"LLM 模型：{self.ins_model}")
        print("=" * 60)

        md_files = sorted(self.subtitle_dir.glob("BV*.md"))
        all_insights = []

        for i, md_path in enumerate(md_files):
            bvid = md_path.stem.split("_")[0]
            title_part = (
                md_path.stem.split("_", 1)[1]
                if "_" in md_path.stem
                else bvid
            )

            print(f"\n[{i+1}/{len(md_files)}] {bvid} - {title_part}")

            # 1. 提取字幕文本
            subtitle_text = self.get_subtitle_text(md_path)
            if not subtitle_text:
                print(f"  ⏭ 无法提取字幕文本，跳过")
                continue

            print(f"  📝 字幕长度: {len(subtitle_text)}字")

            # 2. LLM 提取知识点
            insights = self.extract_insights_with_llm(
                subtitle_text, bvid, title_part
            )
            if insights:
                print(f"  ✅ 提取 {len(insights)} 条知识点")
                for ins in insights[:3]:
                    print(f"     - {ins.get('id', '?')}: {ins.get('statement', '?')[:50]}...")
                if len(insights) > 3:
                    print(f"     ... 还有 {len(insights)-3} 条")

                # 3. 写回 MD 文件
                self.update_md_with_insights(md_path, insights)
                all_insights.extend(insights)
            else:
                print(f"  ❌ 提取失败")

        # 4. 汇总
        print(f"\n{'='*60}")
        print(f"知识点提取完成!")
        print(f"  总计: {len(all_insights)} 条知识点来自 {len(md_files)} 个文件")

        # 5. 保存汇总文件
        summary_path = self.subtitle_dir / "insights_summary.json"
        with open(summary_path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "domain": self.domain,
                    "total_insights": len(all_insights),
                    "files_processed": len(md_files),
                    "insights": all_insights,
                },
                f, ensure_ascii=False, indent=2,
            )
        print(f"  📊 汇总文件: {summary_path}")

        # 按类别统计
        from collections import Counter
        cats = Counter(ins.get("category", "unknown") for ins in all_insights)
        print(f"\n按类别统计:")
        for cat, count in cats.most_common():
            print(f"  {cat}: {count}")
