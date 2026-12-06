# Business research

This is a separate Google Maps research tool. It reads a CSV with `keyword`,
`city`, `state`, and `country`, collects public business profile details, and
exports a MySQL script at `output/businesses.sql`.

## Excluding business names

Edit `exclude-keywords.txt` and add one case-insensitive name fragment per
line. It currently excludes names containing `locator` or `placement`; for
example, `locator` also matches `Locators`. Blank lines and lines beginning
with `#` are ignored.

On each normal collection run, matching saved businesses are removed from
`output/businesses.json` and `output/businesses.sql`, and their downloaded
images are deleted. Matching new listings are skipped. The search checkpoint
is preserved, so exclusion cleanup does not reset collection progress. Run the
collector (not just `--status`) after editing the file to apply changes to
saved results.

## Assisted living and senior-care facilities

`searches.example.csv` contains the three care searches for all 10 listed
cities in each of the 50 states (1,500 searches total). Test with just the
first search and up to three listings:

```powershell
.\.venv\Scripts\python.exe .\business-research\research.py --input .\business-research\searches.example.csv --max-results 3 --max-searches 1
```

For the full CSV with up to three listings per search, omit `--max-searches 1`.
That can collect up to 4,500 listings and may take a long time. The smaller
`facility-searches.example.csv` remains available for a three-row Phoenix-only
test.

For these care searches, the collector checks each facility's public website
home page and up to five same-site links whose URLs or link labels mention
care/living services. It records only care types explicitly named on those
pages, with a short supporting text excerpt and its source URL in
`output/businesses.json`. `output/businesses.sql` includes the detected
services and evidence. When the same facility appears under multiple care
searches, its services and evidence are merged into one record.

Website status is recorded as `website_evidence_found`,
`no_care_services_found`, `demo_or_placeholder`, `website_unavailable`,
`website_missing`, or `not_applicable`. A care type is not inferred just from
the Google Maps search keyword. Pages marked as demo/placeholder data are
excluded from care-service evidence. If a facility website uses different
wording or is mostly JavaScript-rendered, review the profile manually; an
empty detected service list means the collector did not find explicit
supporting language, not that the facility definitely does not offer that
service.

The provided Thrive Elder directory pages identify their facility profiles as
demo placeholders, including Demo Facility A. They are useful for understanding
the directory layout and service labels, but do not provide verified facility
details and should not be treated as real leads.

The SQL table includes a deterministic SHA-256 `unique_code` primary key so
re-running searches updates existing businesses instead of inserting duplicate
rows. `output/businesses.json` is the local checkpoint/data store, and
`output/progress.json` records completed and active searches so interrupted
runs can continue. Keep the output folder with the SQL file if you want to
resume later.

## Run on Windows / PowerShell

From the repository root:

```powershell
Copy-Item .\business-research\searches.example.csv .\business-research\searches.csv
notepad .\business-research\searches.csv
.\.venv\Scripts\python.exe .\business-research\research.py --self-test
.\.venv\Scripts\python.exe .\business-research\research.py --input .\business-research\searches.csv --max-results 3
```

Replace the example rows with your own keywords and locations. Use
`--max-results 3` for a small test; omit it to use the default limit of 20
results per search. The browser opens visibly by default. To check for syntax
or CSV/SQL logic without searching the web, run `--self-test`.
To see completed and next searches without opening Chrome, run:

```powershell
.\.venv\Scripts\python.exe .\business-research\research.py --input .\business-research\searches.csv --status
```

The SQL output is generated locally and can be imported into MySQL, for example:

```powershell
Get-Content -Raw .\business-research\output\businesses.sql | mysql -u YOUR_USER -p YOUR_DATABASE
```

The tool records business name, query/service keyword, phone, publicly listed
email when found on the business website, website, address, city/state/country,
rating/review count when available, Maps URL, and an image URL when Maps exposes
one.

Review data is strict: both an exact 1.0–5.0 rating and a matching numeric
review count must be clearly exposed for the profile. The tool does not guess
ratings or counts from unrelated page text. If Google Maps exposes a photo,
the tool downloads it as a validated JPEG, PNG, or WebP file only after
checking the Google-hosted image response and a minimum file size.

Photo collection is strict: at least five valid photos must be downloaded.
The tool stores no more than seven photos. If fewer than five pass validation,
all partial image downloads are removed and `image_url`, `image_path`,
`image_urls`, and `image_paths` remain empty. Email extraction is also strict:
the regex must match a complete address, the final TLD cannot look like a file
extension, and only the website's own domain or Gmail/Outlook/Hotmail/Live/MSN/
Yahoo/iCloud families are accepted.

Google Maps can change its page structure or require a human verification.
Complete any prompt in the browser, then rerun the same command; saved progress
and business records are retained.
