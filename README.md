# TikTok Activity Data Scraper

This tool turns your TikTok data export into a self-contained HTML report of the creators, hashtags, sounds, and topics you watch most. Hashtags map to about 645 topics through a 50,300-tag lookup table, so `#gymtok`, `#workout`, and `#fitness` all count toward Fitness, and specific tags also record a detail such as Golden Retriever under Dogs.

## Setup

Python 3.11 or newer is required.

```bash
git clone https://github.com/SomethingObvious/tiktok-activity-data-scraper.git
cd tiktok-activity-data-scraper
python -m venv .venv
source .venv/bin/activate   # PowerShell on Windows: .\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

Request your data in the TikTok app under Settings and privacy, Account, Download your data, and pick JSON rather than TXT. Drop either `user_data_tiktok.json` or the downloaded `TikTok_Data_*.zip` directly into the repo root (both are git-ignored).

TikTok places a bot challenge in front of every post page, so scraping requires cookies from a browser session where you are logged in. In DevTools' Network tab, copy the `Cookie` header from any TikTok request into `cookies.txt` (git ignores it automatically), export a Netscape `cookies.txt` file, or set the `TIKTOK_COOKIE` environment variable.

## Running It

`pipeline.py` automatically picks up the newest `user_data_tiktok.json` or `TikTok_Data_*.zip` and `cookies.txt` from the current folder or repo root when you omit `--input` and `--cookies`.

```bash
python pipeline.py --doctor                     # offline check of export, cookies, and progress
python pipeline.py --open                       # scrape, tally, and open the HTML report
python pipeline.py --limit 500 --open           # scrape only your 500 most recent likes
python pipeline.py --source likes,favorites     # scrape both liked and bookmarked videos
python pipeline.py --skip-scrape --open         # rebuild CSVs, analytics, and report locally
python pipeline.py --export-only --open         # instant zero-cookie report from your export alone
```

Useful optional flags on `pipeline.py`: `--since YYYY-MM-DD`, `--until YYYY-MM-DD`, `--recheck-unavailable`, `--tz America/Toronto` (or `local`, `UTC-5`), `--sqlite` (writes a searchable `activity.db`), `--excel-safe` (prefixes formula characters in every generated CSV), `--label-dry-run` (previews labelling batch and token counts), and `--include-export` (adds private watch, search, comment, and following sections to the HTML report). With `--export-only`, the HTML report renders only those export sections. Every underlying script also supports `--help` if you want to run one stage on its own.

On Windows PowerShell, set environment variables with `$env:NAME = "..."` and single-quote raw `Cookie` headers because semicolons separate PowerShell statements:

```powershell
.\.venv\Scripts\Activate.ps1
$env:TIKTOK_COOKIE = 'sessionid=...; ttwid=...'
$env:LABEL_API_KEY = "sk-ant-..."
python pipeline.py --doctor
```

The report lands at `processed_data/activity_report.html` and makes no external network requests. For downstream analysis in Excel, pandas, or SQL, the pipeline saves:

- `scraper_data/scraper_output/post_data.json`: every scraped video or photo carousel with metadata, stats, audio, POI, mentions, stickers, and timestamps (`likedAt` and `createTime` are UTC).
- `scraper_data/scraper_output/unavailable.json`: deleted and private posts skipped on later runs (plus `failed.json` if any requests failed).
- `scraper_data/post_processing/posts.csv`, `creators.csv`, `topics_summary.csv`, `analytics_summary.json`, and (with `--sqlite`) `activity.db`. Note that Excel rounds 19-digit numbers, so import the `id` column as text if you edit `posts.csv` in Excel.

Scraping runs at about one post every two seconds, so 5,000 likes take roughly three hours because TikTok rate-limits faster bursts. Progress saves periodically and on Ctrl+C, so later runs resume where the previous run stopped. If a challenge appears, the scraper backs off with increasing cooldowns and stops after roughly 15 minutes of continuous blocks (usually a sign of expired cookies). Partial progress is kept, and `python pipeline.py --skip-scrape --open` renders what has been collected so far.

## Your Own Topics

Labels come from `post_processing/topics.csv`, which maps over 50,300 hashtags to a topic and optional detail. Generic tags like `#fyp` are marked `FILLER`. Posts without topic-bearing hashtags still get multi-signal fallback topics in `posts.csv` (recorded in `topicSource` as `hashtag`, `diversification`, `entity`, `caption`, `llm`, `unlabelled`, or `none`) and in the report's Topics (All Signals) section. Unknown hashtags are listed in `scraper_data/post_processing/unlabelled_tags.csv`, most frequent first.

To add or override labels by hand, save rows in `my_topics.csv` at the repo root (git-ignored) and re-run `python pipeline.py --skip-scrape`. Rows in `my_topics.csv` override the shipped table, and blank-topic rows are skipped without being deleted when you later run `--label`.

```csv
tag,topic,detail
rizz,Relationships,
sza,R&B,SZA
fyp,FILLER,
```

To label unknown hashtags with a model, pass `--label` (add `--min-posts 2` to skip one-off tags). That step speaks the chat completions API, defaulting to Anthropic (`https://api.anthropic.com/v1` and `claude-haiku-5-5`). Set `LABEL_BASE_URL`, `LABEL_MODEL`, and `LABEL_API_KEY` to point at any hosted or local server (in PowerShell, use `$env:NAME = "..."`). On official HTTPS Anthropic or OpenAI hosts, `ANTHROPIC_API_KEY` and `OPENAI_API_KEY` are also checked if `LABEL_API_KEY` is unset. Results append to `my_topics.csv` after every batch. Adding `--label-posts` also sends captions, sound titles, and suggested words of still-unclassified posts to the model and caches results in `my_post_topics.json` (cap with `--max-posts`).

```bash
export LABEL_API_KEY=...
python pipeline.py --skip-scrape --label --min-posts 2

export LABEL_BASE_URL=http://localhost:11434/v1
export LABEL_MODEL=llama3.2
# Ollama defaults to a 4k context window on smaller GPUs. Raise it or lower --label-batch-size.
export OLLAMA_CONTEXT_LENGTH=8192
python pipeline.py --skip-scrape --label --label-batch-size 40
```

## Limits

This project will not log into TikTok for you, bypass bot challenges without valid cookies, or download video files. TikTok occasionally changes its page markup. Running `python tiktok_post_scraper.py --parse-html page.html` against a saved post page is the fastest way to inspect parser errors.

## Tests

All tests run offline without touching TikTok.

```bash
python -c "import glob, pathlib, subprocess, sys; [subprocess.run([sys.executable, '-m', 'tests.' + pathlib.Path(t).stem], check=True) for t in sorted(glob.glob('tests/test_*.py'))]"
```
