---
name: dalton-market-watch
description: "约定到价或定时提醒：价格触及某个价位、涨跌幅达到阈值，或到了约定时间时，让研究助手回到本对话跟进。用户要求盯价、到价提醒或稍后复查时使用。"
command: dalton-market-watch
depends_on_skills: [dalton-conventions]
feature: wakeups
---

# Market Watch

Fund methodology: .agents/skills/dalton-conventions/SKILL.md — read before the first deliverable.

Schedule a follow-up in this thread when a price reaches a target level, moves by a set percentage, or a scheduled time arrives.

Before including any retrieved price in a deliverable, read `.agents/skills/dalton-conventions/references/evidence-and-sources.md` for evidence labels, source tiers, and data freshness rules.

## When to use

The user asks to be notified when a price reaches a target level or
percentage move, or asks to recheck something later: "tell me if NVDA
breaks 150", "check TSLA again after market open", "review this every
morning before market open".

## Wakeups

To return to this thread when a price reaches a target level or percentage
move, set a `price` trigger with `schedule_wakeup`; the server monitors the
price automatically. For a one-time or recurring time check, use the `at`
or `cron` trigger.

When `schedule_wakeup` is unavailable in this turn, tell the user plainly
that you cannot schedule a wakeup right now, and confirm only actions you
actually completed.

When a price-trigger automation already watches the same level, tell the
user it exists; if they still want this thread to follow up, set the wakeup
as usual.

## Prices you state

Before you state a price in an answer, read it with a fresh `get_quote`;
an earlier number in the thread, your own included, may be stale.

Any price written into a note, slide, table cell, or file is a historical
figure and must include two details beside it: **the retrieval time** and
**the source** (the `get_quote` call).

Include the same retrieval time and source on every metric derived from the
price: market cap, enterprise value, and valuation multiples. See
`.agents/skills/dalton-conventions/references/evidence-and-sources.md`
(§1.2) for the full list of metrics requiring timestamps and the freshness
threshold for each data type.

**When a fresh quote differs from a figure already stated in this thread**,
restate it with both figures and timestamps, and note that the later figure
is used. For example: "We stated 204.10 at 10:42; as of 11:15 it is 207.60,
and the level check below uses the later figure." If the earlier figure is
already in a saved file, update the file and note the change in the reply
that delivers it.
