# Changelog

## 2027-01-01

### Added
- Added `setup-cron-sito.bat` and `scripts/site_cron.py`, which keep https://tiadiff.github.io in line with the public repositories every chosen number of hours. New repositories get a card, a page and search data drafted from their README; new releases update the version and the files, or the whole page when the old texts no longer hold. Nothing is published unless the tests and checks of the site pass. The rules are in `sync.py`, in the repository of the site.

## 2026-12-31

### Changed
- Expanded the featured apps table from 6 to 18 repositories ranked by release downloads and removed the rule that hid repositories pinned on the profile. The local cron runner now uses the same row limit as the card.
- Switched download bars from square-root to logarithmic scaling in both themes so smaller repositories are easier to compare with the leader. The counts and ranking are unchanged.

## 2026-12-29

### Fixed
- Embedded the content hash directly in generated SVG filenames (`stats-overview-{theme}-{hash}.svg`) and auto-cleaned old versions so GitHub and browser caches immediately display updated stats without a 5-minute delay.
- Replaced time-based `.cron.lock` checks with an OS-level process lock so interrupted runs never block `Aggiorna-Vetrina.bat` or `setup-cron-stats.bat`, added concurrent repository stats fetching with live progress logging, and returned distinct exit status for genuine lock conflicts.

## 2026-12-28

### Changed
- Restored the full-width two-card SVG dashboard README layout with improved dark-mode text hierarchy, card header alignment, wider repository name columns, and refined footnote sizing.
- Compacted SVG dashboard typography on a 980px canvas, expanded top KPIs to 5 tiles, and added a dedicated Top Release Downloads section plus extra clone/download columns in Page Views.
- Consolidated all repository statistics into a single duplicate-free 860px SVG card with 4 KPI tiles (removing Forks) and one unified Top 8 release downloads table showing downloads, clones, views, and stars.
- Upgraded the unified SVG card with per-repository app icons, inline metric icons, shortened progress bars, unique cloners tracking, release counts, and extended ordinal latest-release dates.
- Standardized all KPI tiles to all-time totals (removing 14-day windows), clarified the footer release-share text, and added the extended-format last-updated date inside the SVG card footer.
- Added total clones column with icon alongside unique cloners (truncating long repo names to fit cleanly) and removed the outer SVG card border to avoid a box-in-box look inside GitHub's README container.

### Fixed
- Added content-hash cache-busting query strings to README SVG asset URLs so GitHub immediately serves updated cards, and consolidated the extended last-updated timestamp into the SVG card footer.

## 2026-12-26

### Added
- Automated daily public repository statistics tracker (clones, views, release downloads, stars, and forks) with persistent history and GitHub Actions workflow.
- One-click Windows scheduled task setup (`setup-cron-stats.bat`) and silent background cron runner (`scripts/cron_runner.py`) with safe cloud workflow fallback.
- Interactive CLI in `setup-cron-stats.bat` to enable/disable the hidden-window cron job with configurable hourly interval and optional Windows toast notifications (`--notify`).

### Changed
- Redesigned profile README layout with theme-aware dark/light SVG cards at the top, removed unique metrics, separated repository page views into a dedicated bottom section, and added clearer concise metric explanations.
- Simplified README output to display only the two theme-aware stats SVG cards and the last-updated timestamp.
- Added aligned cumulative total, 14-day, and all-time per-repository columns with scope tags to both SVG stat cards.
- Excluded `VIctory-NVIDIA-LowStutter` from statistics tracking and expanded both SVG cards to show the top 10 repositories.
- Updated top SVG card subtitle to clarify public-only scope with dynamic private repository count and enlarged card typography for readability.
- Increased footnote font size to 13.5px across both SVG cards while preserving muted gray styling.
- Added Italian GMT date/time to the README last-updated line and enlarged the top SVG card updated-timestamp pill to 13px.
- Converted the Italian README timestamp to Europe/Rome local time with automatic GMT+1/GMT+2 daylight saving support.
- Switched SVG repository progress bars from linear to square-root scaling so smaller repositories remain clearly visible alongside top outliers.
- Replaced gray text with crisp white text across dark-mode SVG cards for maximum readability.

### Fixed
- Scheduled first automatic run after the configured hour interval when an immediate sync is selected, preventing lock-file collisions with step 3.

### Removed
- Removed the redundant top-right `Updated ... UTC` pill from the Public Repository Activity SVG card.
- Removed the `Public Repository Activity` title from the top SVG card and tightened vertical spacing.

### Fixed
- Scheduled first automatic run after the configured hour interval when an immediate sync is selected, preventing lock-file collisions with step 3.

### Removed
- Removed the redundant top-right `Updated ... UTC` pill from the Public Repository Activity SVG card.
- Removed the `Public Repository Activity` title from the top SVG card and tightened vertical spacing.
