# Changelog

## 2026-12-26

### Added
- Automated daily public repository statistics tracker (clones, views, release downloads, stars, and forks) with persistent history and GitHub Actions workflow.
- One-click Windows scheduled task setup (`setup-cron-stats.bat`) and silent background cron runner (`scripts/cron_runner.py`) with safe cloud workflow fallback.

### Changed
- Redesigned profile README layout with theme-aware dark/light SVG cards at the top, removed unique metrics, separated repository page views into a dedicated bottom section, and added clearer concise metric explanations.
