# Change Log

## Unreleased

- Expand the final summary with file counts by extension, processing rate, ExifTool versus Hachoir date counts, cleanup results, and leftover-scan time; aggregate empty-directory cleanup logs and stop the progress timer cleanly.
- Read video metadata in batches of up to 100 files per ExifTool launch, cache the ExifTool path and output directories, and use one `os.stat()` call for both filesystem timestamps. Report stage timings to compare future large runs.
- Use ExifTool first to read MOV/MP4 creation dates, with Hachoir as a fallback. ExifTool is discovered on `PATH` or in the per-user Windows install directory.
- Convert filesystem timestamps directly and continue when Windows cannot read a file timestamp; retain the failure reason for the final report.
- Make file move success/failure flow back to the sorting logic so failed moves are not counted as successfully sorted.
- Track per-file processing issues in memory and report only files still in the source, with their recorded reasons, after the normal statistics. Suppress per-file success and routine metadata log entries to keep logs smaller.
- Add total successful moves and total files left in the source to the statistics and final report.
- Scan the `os.walk` file list and skip the target directory if it is nested under the source, avoiding reprocessing output files.
- Fix the modification-date sorting path to pass the required folder-naming argument to `moveFile`.
- Add `requirements.txt` for the third-party Python packages used by the sorter.
- Parse recurring dates in `MM/DD`, `YYYY/MM/DD`, or `MM/DD/YYYY` format. Any supplied year is ignored when matching recurring month and day, and an explicit leap year supports February 29 on Python 3.15.
- Accept both `YYYY/MM/DD` and `MM/DD/YYYY` for special-day and range config dates, and document both supported formats.
- Ignore the personal sorter configuration and generated sorter logs so they stay local and are not added to Git.
- Preserve CSV event names as entered, including spaces and capitalization; separate the date prefix from the event with a space. Format date-range prefixes with `to` and spaces.
- Accept full year-bearing date values in `recurringDay` CSV rows while continuing to match those entries every year by month and day.
- Replace machine-specific fallback paths in the sorter with generic local paths; leave the separate media-info test helper out of public changes because it contains a user-specific path.
- Avoid trailing spaces in destination folders when a recurring or special-day CSV row has a blank `dirName`; use the date or range prefix by itself.

### Runtime setup

- ExifTool 13.61 was installed in the local Windows user profile and added to that user's `PATH`. The Python script also checks that per-user install location directly. Other machines need ExifTool installed or can rely on the Hachoir fallback.
- Pillow 13.0.0, Hachoir 3.4.0, and ExifRead 3.5.1 are installed in both the Python 3.15 interpreter selected by `python` and the Python 3.13 Store interpreter selected by `py -3.13`, aligned with `requirements.txt`. Imports were verified in Python 3.15. Use the same interpreter consistently to run the sorter and install its packages.
