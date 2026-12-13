<p align="center">
  <img src="Dialga.png" alt="Dialga, a blue dragon holding the ChatGPT logo" width="144" height="144">
</p>

<h1 align="center">Dialga</h1>

<p align="center">Track Codex usage and ChatGPT subscription quota from the macOS menu bar.</p>

<p align="center">
  <a href="README.zh-CN.md">简体中文</a> ·
  <a href="#features">Features</a> ·
  <a href="#quick-start">Quick Start</a> ·
  <a href="#quota-efficiency">Quota efficiency</a>
</p>

## Overview

Dialga pairs Codex usage on this Mac with official ChatGPT quota readings for the same period. See how many tokens each model processes per percentage point of weekly quota, then trace usage by project, worktree or session.

## Features

| Where to look | What you can do |
| --- | --- |
| Menu bar | Check five-hour and weekly balances, reset countdowns and today’s usage by model. |
| Usage → Combinations | Compare cache hit rates, time to first token and output speed by model, reasoning effort and requested speed tier. |
| Sessions | Explore usage by Git repository and worktree. Search by path or session ID. |
| Quota | Compare [quota efficiency](#quota-efficiency) and daily trends by model. Review weekly windows and plans. |
| Settings | Switch languages, choose a menu bar metric, set the refresh interval or adjust [model weights](#model-weights). |

## Quick Start

**[Download Dialga for Apple silicon (ZIP)](https://github.com/Umarua-chan/dialga/releases/download/v1.0.0/Dialga-1.0.0.zip)** · [Release notes and SHA-256 checksum](https://github.com/Umarua-chan/dialga/releases/tag/v1.0.0)

This build runs on Apple silicon (arm64). Dialga requires macOS 13 or later and Python 3.9 or later. Run Codex on this Mac to create session logs under `~/.codex/`. Git enables worktree grouping.

The app has an ad hoc signature. It has no Developer ID signature or Apple notarization. Gatekeeper may display a warning or block the app.

1. Double-click the ZIP in Finder to extract `Dialga.app`.
2. Drag `Dialga.app` to **Applications**.
3. Open Dialga from **Applications**. A gauge appears in the menu bar.

- To switch to English, right-click the gauge and choose **设置 → 语言 / Language → English**. Dialga defaults to Simplified Chinese, applies your choice immediately and remembers it across launches.
- Click the gauge to check your balance and reset countdown. If **5h** lacks a valid reading, the menu bar falls back to **Week** until five-hour readings resume, provided a weekly balance is available.
- Right-click the gauge and choose **Quota** to see weekly readings. If both pools are available, select **Primary** or **Reserve** to view them separately.

Dialga reads local Codex logs and saved records without contacting the quota API. **Usage** shows local token counts even when quota readings are missing.

<details>
<summary>Python paths and compressed logs</summary>

Dialga uses the first executable it finds in this order — `/opt/homebrew/bin/python3`, `/usr/local/bin/python3`, `/usr/bin/python3`. To read zstd-compressed logs, it needs built-in zstd support in Python 3.14 or later, the `zstandard` module available to that interpreter, or the `zstd` command.

</details>

### Build from source

Install Xcode Command Line Tools with Swift 5.9 or later. From the repository root, run the following command.

```sh
./package.sh build
```

The script creates `build/Dialga.app` and a ZIP file for your Mac’s architecture. The app uses an ad hoc signature without notarization. Open `build/Dialga.app` in Finder.

If either output exists, the script stops. In that case, replace `build` with an empty directory and run the command again.

## Quota efficiency

In **Quota**, select a model and switch between **Raw tokens** and **Weighted tokens** to see daily trends. Hover over a row to check usage, weights and points used. Click the circled exclamation mark beside **Weighted / 1%** for the formula.

**1% means one percentage point of weekly quota.** A rise from 7% to 9% uses 2 points. The **Plus weekly equivalent** group measures usage in points of Plus weekly quota within the same pool. Dialga multiplies each increase by the tier’s verified weekly multiplier for the entire interval, then adds the results. The Plus multiplier is 1.

The **Pro** filter covers all Pro tiers. Without a verified multiplier for a tier and period, Dialga reports that tier’s own points under **Pro native weekly quota**. Numbers distinguish groups with the same name. **Unknown plan** has a separate group. A week with a plan change appears under each affected plan. Only matching intervals count toward efficiency. The filter leaves the official readings at the top unchanged.

### Raw and weighted tokens

For each model in a quota group, Dialga totals tokens and points over **the same eligible intervals** before dividing. Daily trends use the same calculation for each local date. Incomplete input or cache records produce **—** for the weighted result. Raw counts remain available.

- Raw tokens = total input + output. Input includes cache reads. Output includes reasoning tokens.
- Weighted tokens = uncached input × input weight + cache reads × cache weight + output × output weight. Uncached input = total input − cache reads.
- Raw tokens / 1% = total raw tokens ÷ sum of weekly quota points used in those intervals.
- Weighted tokens / 1% = total weighted tokens ÷ sum of weekly quota points used in those intervals.

For example, suppose `gpt-6.1-terra` has two eligible intervals in one Plus week. Its weights for uncached input, cache reads and output are `1:0.05:5`.

| Weekly quota used | Total input | Cache reads | Output | Raw tokens | Weighted tokens |
| --- | ---: | ---: | ---: | ---: | ---: |
| 7% → 9% | 95,000 | 80,000 | 5,000 | 100,000 | 44,000 |
| 9% → 12% | 40,000 | 20,000 | 10,000 | 50,000 | 71,000 |

The first interval yields `(95,000 − 80,000) × 1 + 80,000 × 0.05 + 5,000 × 5 = 44,000` weighted tokens. The second interval has half as many raw tokens. Its higher uncached input and output counts give it a larger weighted total.

The model row shows **30K** raw tokens per point, `(100,000 + 50,000) ÷ (2 + 3) = 30,000`, and **23K** weighted tokens per point, `(44,000 + 71,000) ÷ (2 + 3) = 23,000`. Both use the 5-point increase. If these are the only local tokens through the 12% reading, **Window history** shows **12.5K** for the week, `150,000 ÷ 12 = 12,500`.

### Model weights

Go to **Settings → Advanced → Weighted tokens → Model weights**. Both **Advanced** and **Model weights** start collapsed. Press **⇧⌘M** in Settings to open the table directly.

The [built-in weights](Sources/Dialga/QuotaWeights.swift) use [OpenAI’s token rates for individual plans](https://learn.chatgpt.com/docs/pricing?codex-pricing-plans=individual#token-rates). Divide each of a model’s three Standard speed rates by **that model’s own uncached input rate**. For GPT-6.1 Terra, the result is `(25, 1.25, 125) ÷ 25 = (1, 0.05, 5)`. Standard and Fast share the same weights.

On launch and refresh, Dialga automatically adds new models found in usage or history. Models outside the built-in table receive `1:0.1:5` by default, even without weekly samples. You can adjust each of the three weights independently. Enter a finite, nonnegative number. Press Return or leave the field to save. Invalid entries revert to the saved value.

Dialga saves custom weights locally and immediately recalculates the model’s historical weighted efficiency and daily trends. Raw token counts, official readings and sample boundaries stay the same.

### Fill in missing plans

Official plans take precedence. For readings without a plan, Dialga uses your choice for that week. Without a manual choice, Dialga infers Plus only between official Plus readings for the same verified account and pool. Both ends of the interval need evidence that the weekly and five-hour windows were reported together. Organization plans, conflicting readings or insufficient evidence leave the plan unknown. A missing five-hour window never implies Pro.

1. In **Quota**, click **Filter unknown**. This option appears when the selected pool has weeks with missing plans.
2. Click **Window history** to jump to the list.
3. Click **Select multiple** and check weeks that share a plan. **Select all** covers only editable weeks in the current filter.
4. Choose Plus, Pro 100, Pro 200 or Pro 500.
5. Check the selected week count and click **Apply**.

To correct an inferred plan for one week, use **Plan** in the week’s details. **Reset to automatic** clears manual choices for one or more weeks. Changing the pool or filter clears the selection, as does **Cancel**. Dialga saves choices locally by account, pool and week and applies them only to missing plans. Weeks without a verified account or window ID are read-only.

### Which samples count

For **model efficiency**, Dialga pairs readings within one verified account, pool, week and original plan tier. The first reliable reading sets the baseline. Usage accumulates while the percentage stays flat. When it rises, Dialga counts usage after the baseline through the rise, including the endpoint. A plan change or conflicting readings reset the baseline. After a drop, the next baseline must reach or exceed the previous peak.

Tokens from **automatic safety reviews** (`codex-auto-review`) remain in local usage and history. Dialga excludes them from raw and weighted efficiency, daily trends, single-week efficiency and the weights table. In mixed intervals, only the remaining usage determines eligibility. Points from review-only intervals never carry over to adjacent intervals.

Each interval needs usage on one local date, one known model and known requested speed tiers. Different reasoning efforts, Standard and Fast can share an interval. Each increase counts once. Dialga skips overlapping intervals, incomplete history and intervals without local usage. Days without samples stay blank.

In **Window history**, **single-week efficiency** equals eligible local tokens through the last official reading divided by the cumulative weekly points used at that reading. The count includes both the window start, seven days before the official reset, and the reading itself. The **Full-window local tokens** count includes later usage up to, but excluding, the reset instant. A plan change, overlap, conflicting readings, incomplete data or zero points can leave the weekly ratio blank. Selecting one week leaves the model table unchanged. It includes eligible intervals across all matching weeks.

Rounding, reporting delays and shared quota used by other devices or ChatGPT chats can affect the ratios. Weighted tokens are for comparison only. They cannot predict subscription charges or plan limits. See the [calculation notes in Chinese](CALCULATION.md).

## Local data and privacy

Dialga reads sessions, archives, configuration, sign-in metadata and feedback tags under `~/.codex/` without modifying them. It uses Git to identify worktrees and sends no telemetry. On first launch, Dialga imports available Codex usage, quota records and menu preferences from Tokei Fork, leaving the source files unchanged.

Keep `~/Library/Application Support/Dialga/` private. Files in this folder can contain project paths and session identifiers.

## License

[MIT license](LICENSE) · [Third-party notices and upstream licensing caveats](THIRD_PARTY.md) · [Font license](Fonts/SpaceGrotesk-OFL.txt)

Dialga is an independent project with no affiliation with OpenAI.
