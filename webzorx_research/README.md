# Webzorx research

This research uses the shared Google Maps collector to find web development
agencies in Patna, Bihar, India. It collects the business details and website
contact information available through the existing collector, but skips images.

Run from the repository root when ready to collect:

```powershell
.\.venv\Scripts\python.exe .\business-research\research.py --input .\webzorx_research\searches.csv --output-dir .\webzorx_research\output --no-images
```

The collector writes `businesses.json`, `businesses.sql`, and `progress.json`
under this folder's `output` directory. Re-running the same command resumes
using the saved progress. The output files are initialized separately and start
empty; existing `business-research/output` data is not copied or modified.

Add future keyword/location combinations as rows in `searches.csv`, with one
keyword and city/state/country per row. Duplicate rows differing only in
capitalization or whitespace are treated as the same search. `progress.json`
records completed searches, and each business record's `found_in_searches`
lists every distinct keyword/location combination that found it. A business is
stored once using its Google Maps place ID, even when multiple searches find it.
