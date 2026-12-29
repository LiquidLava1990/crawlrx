# Runtime reliability and performance

The changes below are grouped by the behavior each regression checks. Run
`python -m pytest tests/test_runtime_quality.py tests/test_captcha_handoff.py`
from the package root after installing the test dependencies.

| Round | Behavior checked |
| ---: | --- |
| 1 | A cancelled batch item leaves completed results intact. |
| 2 | A batch memory failure propagates to the caller. |
| 3 | A malformed dispatcher result becomes a failed job. |
| 4 | A 100-item queue with two busy workers keeps 98 items waiting. |
| 5 | Shutdown cancels workers and records unfinished jobs as failed. |
| 6 | History eviction preserves jobs waiting to retry. |
| 7 | Queue statistics resolve before a job ID lookup. |
| 8 | Queue submission accepts the operation name while checking nested URLs. |
| 9 | Memory-only replacements invalidate older persisted values. |
| 10 | Corrupt, expired and future-dated search entries count as misses. |
| 11 | Cache keys preserve field boundaries even with embedded delimiters. |
| 12 | Search deduplication respects ports, IPv6 and path case. |
| 13 | Search redirects retain percent-encoded target values. |
| 14 | Dates use UTC and out-of-range ages return no date. |
| 15 | Plain text collapses whitespace while Markdown retains block boundaries. |
| 16 | Empty main elements no longer hide article text. |
| 17 | Metadata reads the title from the meta content attribute. |
| 18 | Metadata respects the document base and isolates malformed links. |
| 19 | The human CAPTCHA deadline covers a stalled browser and rejects invalid waits. |
| 20 | Malformed human handoff responses return a structured challenge report. |

## Human handoff image

For a local deployment with SearXNG and human challenge reporting, run

```sh
docker compose -f docker-compose.yml -f compose.handoff.yml up -d --build --wait crawlrx
```

The default host binding is loopback. A blocked request reports
`captcha_required` with human instructions. The headless service cannot
display a desktop window. Use the desktop browser handoff for interactive work.
