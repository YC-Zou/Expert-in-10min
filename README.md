# 🚀 Expert-in-10min

**Build a verified domain knowledge base in 10 minutes — powered by multi-source AI extraction.**

Enter any domain name. The pipeline automatically crawls Bilibili / Zhihu / Baidu / WeChat, extracts structured insights, classifies them into a 4-tier pyramid, cross-validates across sources, and outputs a confidence-scored learning roadmap.

> ⚠️ **This is a DEMO version — actively under development.** Features may break, outputs may be incomplete. Expect rapid iteration.

[中文文档](README_cn.md)

---

## 😰 Sound Familiar?

- **"I have a presentation tomorrow but haven't even entered the field yet."**
- **"I spent a whole weekend hunting across Bilibili, Zhihu, WeChat — still no big picture."**
- **"I need a structured curriculum for this domain, but everything is scattered."**

If any of these hit home — this tool is for you.

Expert-in-10min automates the entire **search → collect → structure → validate** loop. Type a domain name, wait a few minutes, get a confidence-scored knowledge base with a beginner-to-expert roadmap.

For any domain you type in, the system:

1. **Crawls** video subtitles + article text from 5 Chinese platforms
2. **Normalizes** everything into YAML-frontmatter Markdown
3. **Extracts** actionable insights via LLM (Claude)
4. **Deduplicates** and sorts into a 4-tier knowledge pyramid
5. **Cross-validates** insights against independent sources → P0/P1 confidence
6. **Generates** a beginner-to-expert learning roadmap

---

## 🏗 Architecture

```
                          ┌──────────────────┐
                          │   User Input     │
                          │  (domain name)   │
                          └────────┬─────────┘
                                   │
                                   ▼
    ┌──────────────────────────────────────────────────────────────┐
    │                   Step 1 · Multi-Source Crawl               │
    │                                                              │
    │  ┌───────────┐ ┌───────────┐ ┌───────────┐ ┌───────────┐   │
    │  │ Bilibili  │ │  Zhihu    │ │ Baidu     │ │ Baike     │   │
    │  │ Search API│ │Playwright │ │Playwright │ │Playwright │   │
    │  │ Audio DL  │ │ + Chrome  │ │ + Chrome  │ │ + Chrome  │   │
    │  │ ffmpeg    │ │ + Stealth │ │ + Stealth │ │ + Stealth │   │
    │  │ Whisper   │ │ persistent│ │ link      │ │ shared    │   │
    │  │ CC sub    │ │ context   │ │ extraction│ │ profile   │   │
    │  └─────┬─────┘ └─────┬─────┘ └─────┬─────┘ └─────┬─────┘   │
    │        └──────────────┼─────────────┼─────────────┘         │
    │              ┌────────┴─────────────┘                       │
    │              │  WeChat (Sogou → redirect → mp.weixin)       │
    │              └──────────────────────────────────────────────│
    └───────────────────────────────┬──────────────────────────────┘
                                    │ raw text + metadata
                                    ▼
    ┌──────────────────────────────────────────────────────────────┐
    │                   Step 2 · Normalize                         │
    │                                                              │
    │   All content → YAML frontmatter + Markdown                 │
    │   Fields: doc_id · source_type · quality_score (1-5)        │
    └───────────────────────────────┬──────────────────────────────┘
                                    │ standardized docs
                                    ▼
    ┌──────────────────────────────────────────────────────────────┐
    │               Step 3 · LLM Insight Extraction                │
    │                                                              │
    │   Claude CLI → structured insights per document              │
    │   ┌────────────────────────────────────────────┐             │
    │   │  statement   one-sentence actionable insight│             │
    │   │  section     认知│理解│掌握│创造            │             │
    │   │  category    domain-adaptive sub-class      │             │
    │   │  confidence  high / medium / low            │             │
    │   │  evidence    original text reference        │             │
    │   └────────────────────────────────────────────┘             │
    └───────────────────────────────┬──────────────────────────────┘
                                    │ raw insights (duplicates possible)
                                    ▼
    ┌──────────────────────────────────────────────────────────────┐
    │              Step 3.5 · Deduplicate & Re-classify            │
    │                                                              │
    │   LLM deep-merge → 4-tier pyramid × domain categories      │
    │   ≤4 insights per tier · ≤16 total                          │
    │                                                              │
    │   🧱 Know      💡 Understand   🔧 Master    🚀 Create       │
    │   terms·facts  why·logic      how·methods   innovate·teach  │
    └───────────────────────────────┬──────────────────────────────┘
                                    │ deduplicated insights
                                    ▼
    ┌──────────────────────────────────────────────────────────────┐
    │               Step 4 · Triple Cross-Validation               │
    │                                                              │
    │   LLM semantic cross-check: insights backed by ≥2 sources   │
    │                                                              │
    │     Source A ──┐                                              │
    │     Source B ──┼──► P0 (3+ sources) or P1 (2 sources)       │
    │     Source C ──┘                                              │
    └───────────────────────────────┬──────────────────────────────┘
                                    │ validated insights
                                    ▼
    ┌──────────────────────────────────────────────────────────────┐
    │                       Output                                 │
    │                                                              │
    │   🗺 Learning Roadmap    💡 Knowledge Map    ✅ Verified Set  │
    │   4 stages, goals &     4-tier pyramid ×    P0/P1 insights   │
    │   skills per stage       domain categories   with source IDs │
    └──────────────────────────────────────────────────────────────┘
```

---

## 🛠 Tech Stack

| Layer | Tool | Purpose |
|-------|------|---------|
| Backend | **FastAPI** + Uvicorn | REST API + SSE real-time push |
| Frontend | Vanilla HTML/CSS/JS | Zero-build dark dashboard |
| Browser Automation | **Playwright** + system Chrome + Stealth | Anti-detection crawling (Zhihu / Baidu / Baike / WeChat) |
| Speech-to-Text | **faster-whisper** | Bilibili audio → Chinese subtitles |
| Audio Processing | **ffmpeg** | m4s → WAV conversion |
| LLM | **Claude CLI** (`claude -p`) | Insight extraction, dedup, validation, roadmap |
| Chinese NLP | **OpenCC** | Traditional → Simplified conversion |
| Config | **PyYAML** | Domain configuration files |

---

## 📁 Project Structure

```
expert-in-10min/
├── index.html          # Dark-themed dashboard (live logs + insight cards)
├── server.py           # FastAPI backend (API + SSE + pipeline orchestration)
├── scripts/
│   ├── config.yaml     # Domain config template (keywords, limits, term fixes)
│   ├── kb_builder.py   # CLI entry point (init / login / scrape / bilibili / full)
│   ├── bilibili.py     # Bilibili crawler (Search API → audio DL → Whisper)
│   ├── platforms.py    # Article crawler (Playwright + Chrome + Stealth)
│   └── postprocess.py  # Post-processing (t2s + homophone fix + LLM extraction)
└── knowledge_base/     # Output directory
    └── {domain}/
        ├── config.yaml           # Run config for this domain
        ├── pipeline_result.json  # Pipeline result summary
        ├── subtitles/            # Bilibili transcripts (MD + JSON)
        ├── 07_expert_replay/     # Zhihu / WeChat articles
        ├── roadmap/              # Learning roadmap documents
        └── auth_states/          # Playwright persistent login states
```

---

## ⚡ Quick Start

### Web UI (recommended)

```bash
# 1. Install dependencies
pip install fastapi uvicorn PyYAML faster-whisper OpenCC playwright requests beautifulsoup4 lxml
brew install ffmpeg
npm install -g @anthropic-ai/claude-code   # for LLM-powered extraction

# 2. Start the server
python3 server.py
# → opens http://localhost:8765

# 3. Type a domain name and click "🚀 Start"
```

### CLI (headless)

```bash
cd scripts/

# Init config
python3 kb_builder.py init

# First-time platform login (one-time, state persists)
python3 kb_builder.py login zhihu
python3 kb_builder.py login baidu_search

# Crawl Bilibili video subtitles
python3 kb_builder.py bilibili

# Crawl article platforms
python3 kb_builder.py scrape --all

# Post-process + extract insights
python3 kb_builder.py postprocess
python3 kb_builder.py insights

# Full pipeline in one command
python3 kb_builder.py full
```

---

## 🔄 Pipeline in Detail

### Step 1 — Multi-Source Crawl

| Source | Method | Notes |
|--------|--------|-------|
| **Bilibili** | Search API → playurl API → audio download → ffmpeg → faster-whisper | CC subtitles preferred; Whisper fallback; short videos prioritized (≤600s) |
| **Zhihu** | Playwright + system Chrome + persistent context + stealth | Manual login once → auto-persist cookies |
| **Baidu Search** | Same as Zhihu | Extracts high-value outbound links (baike / zhihu / wechat) |
| **Baidu Baike** | Same, shares login profile with Baidu Search | Direct entry page crawl |
| **WeChat** | Playwright + Sogou WeChat search → auto-follow redirects → mp.weixin.qq.com | |

### Step 2 — Normalize

All content stored as **YAML frontmatter + Markdown** with unified schema:

```yaml
---
doc_id: KB-007
source_type: whisper_transcript   # or zhihu_article / baidu_baike / wechat_article
quality_score: 4                  # 1-5 credibility
extracted_insights: 0
---
```

### Step 3 — LLM Insight Extraction

Each document → Claude → structured insights with:

- **statement** — actionable one-liner (context + action + causation)
- **section** — 4-tier pyramid: `Know / Understand / Master / Create`
- **category** — auto-inferred domain sub-classes (not hard-coded)
- **confidence** — `high / medium / low`
- **evidence** — verbatim source reference

### Step 3.5 — Deduplicate & Re-classify

LLM deep-merges all raw insights, removes semantic duplicates, re-sorts into the 4-tier pyramid with domain-adaptive sub-categories. Max 4 insights per tier, ≤16 total.

### Step 4 — Triple Cross-Validation

LLM performs semantic-level cross-checking: insights confirmed by ≥2 independent sources get labeled **P0** (3+ sources) or **P1** (2 sources).

### Output

| Artifact | Description |
|----------|-------------|
| 🗺 **Learning Roadmap** | 4 stages (Beginner → Intermediate → Advanced → Expert) with goals, skills, recommended resources |
| 💡 **Knowledge Map** | Insights organized by 4-tier pyramid × domain sub-categories |
| ✅ **Verified Set** | P0/P1 cross-validated insights with supporting source IDs |

---

## 🔮 Roadmap

- [ ] **Parallel crawling** — asyncio concurrent platform scrapers (est. 2× speedup)
- [ ] **Incremental updates** — skip existing docs, only extract new content
- [ ] **Vector search** — Embedding + vector DB for semantic retrieval and auto-clustering
- [ ] **Knowledge graph** — extract causal / containment / opposition relations for visual exploration
- [ ] **English sources** — YouTube / Reddit / Medium crawlers
- [ ] **Hardened validation** — rule engine for reproducibility checks on data-type insights
- [ ] **Whisper fine-tuning** — domain-specific vocabulary to reduce homophone errors
- [ ] **Social-signal scoring** — weight confidence by Bilibili plays/favorites, Zhihu upvotes/comments, WeChat reads/likes (`score = α·LLM_conf + β·norm_social_signal + γ·source_authority`)
- [ ] **Web UI v2** — knowledge base history, side-by-side comparison, PDF/Notion export

---

## 📄 License

MIT
