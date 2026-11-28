# Antigravity Model & Delegation Strategy

This repository prioritizes **maximum visual quality and creative excellence over pure efficiency**.

## Model Tier Guidelines

### 1. Primary Autonomous Execution: `Carbon (High)`
- The scheduled curator automation (`GTA 6 Viral Shorts Curator`) runs on `--model=gemini-4-carbon-high`.
- Use Carbon (High) for all complex reasoning:
  - Viral moment curation & creative evaluation of streamer clips.
  - Punchy 3D hook copywriting (action words, numeric anchors, viral tension).
  - Streamer facecam framing assessment & visual QA on rendered frames.
  - Multi-platform publishing orchestration & autonomous code bug-fixing.

### 2. Micro-Task Delegation: Light/Flash Subagents
When the agent needs to perform low-complexity, high-volume, or purely mechanical tasks that do not impact output creativity or visual quality, delegate them to `flash` or `flash_lite` subagents via `invoke_subagent` to conserve primary reasoning tokens:
- **Research / File Search**: broad directory scans or dependency lookups (`flash_lite` or `research`).
- **Mechanical Formatting & Syntax Checks**: linting, running test suites, or checking status logs.
- **Diagnostics Probing**: periodic external API ping checks or doctor status parsing.

### 3. Critical Rule: Never Degrade Output Quality
- Overlays, typography, supersampling, audio normalization (-14 LUFS), vector icons, and closed-GOP encode standards must never be bypassed for speed or economy.
