# New book synchronization

The book sync and heatmap use [WeRead Skills 1.0.7](https://github.com/Tencent/WeChatReading/blob/0db7d475d3fa959fa630d47b7df3fbc0c92ee3c9/skills/SKILL.md).
Every request sends the reviewed `skill_version` alongside the API name and
parameters. When a successful reply contains both business data and an
`upgrade_info` notice, the client logs the notice once and uses that reply.
A notice alone cannot count as a successful read. Imported books follow the
same validation rules as catalog books.

The twice-daily sync includes shelf books and personal notebooks outside the shelf.
The configured schedule is 14:00 and 22:30 Asia/Shanghai (06:00 and 14:30 UTC).
GitHub scheduled events can be delayed or dropped under load; these are requested
start times, not guaranteed start or completion times. An independent cloud
scheduler can use the existing workflow_dispatch endpoint if punctual triggering
is required. See https://docs.github.com/en/actions/how-tos/troubleshoot-workflows.
Runs update the existing WeRead page and deduplicate notes.

The sync checks the IDs, order, text, note type and child flags returned by
Notion. If the response is missing or inconsistent, it reads the page again.
It accepts the batch only if the new blocks appear at the intended position,
the previous block IDs remain in order and all nested quotes match. It then
continues from the confirmed block ID. If verification fails, the incremental
queue retains the book. The next run checks what already exists before
adding missing notes. The sync never blindly resends an uncertain append.

Start-date policy:

1. Prefer a positive `startReadingTime` returned by the official gateway.
2. If unavailable, use the earliest available personal note creation time or
   reading-position timestamp accompanied by positive reading/listening time.
3. Label the fallback in `Start Date Source` as an observed activity date, not a
   guaranteed first-read date. The gateway does not expose a complete per-book
   daily history; earlier activity predating the first sync may be unavailable.
4. An explicit official start date replaces any differing local start date,
   even if the local date is earlier or its provenance is unknown. When the
   official start date is unavailable, keep the earliest observed fallback;
   estimates never replace a date labelled as an explicit official start date.
5. Derive `Year Started` from the date retained in Notion. Books with no start
   time, personal notes, or positive reading/listening time stay undated.

The sync creates the `Start Date Source` text property if it is missing. Existing
unlabelled historical dates keep their provenance unknown unless changed.
Dates are interpreted in Asia/Shanghai. Invalid/missing timestamps are ignored;
publication dates, import dates and zero-duration position records are not used.

Run regression checks with `python -m unittest discover -s tests -q`.

## Reading position and existing progress formulas

Completion is permanent: an existing Read status, completion date, or stored
100% progress keeps a book Read at 100%, even if a later source position moves
backwards. An official finishTime or finishReading=1 flag also counts as completion
regardless of the current position. A finish flag without a date does not invent
a completion date. Current Page stays equal to Total Page (including when total
metadata changes); if the source omits the total, the existing total is used.
An explicit official finishTime replaces a differing completion date. When it
is unavailable, the existing completion date is preserved. Highlights, thoughts, chapter
position and last-read activity continue syncing. Full estimated pages alone
are not treated as evidence of completion.

`Total Page` retains the original estimated-page convention: full book word
count divided by 550 and rounded (minimum 1 for a nonempty book). `Current Page`
is the rounded-up result of `Total Page * progress / 100`, including an explicit
0 for unread books. These are estimates for the existing Notion formula, not
printed edition page numbers. Both properties update on every successful sync;
the `Page Count` formula and progress display settings are left unchanged.

`Total Words` stores the official book-level `wordCount`, or sums every chapter's
`wordCount` from the complete official directory when the book-level field is
absent. Incomplete chapter counts remain unknown; note-only chapter metadata
must never be summed as the full book. The directory response is reused for
the current chapter to avoid duplicate requests. `Current Chapter`
resolves the current reading `chapterUid` to its title, reusing available note
metadata or fetching the official chapter directory when needed. Chapter IDs
are never treated as array positions. Unavailable chapter titles are labelled
explicitly. Missing word counts do not overwrite existing page/word counts.

Existing blank author and genre properties are filled when the source provides
them; existing nonempty values are preserved. Known categories use the English
genre map. Unmapped categories retain their original official label instead of
being discarded. Personal ratings and review fields are not invented from the
community rating or from the mere absence of a review.

## Matching historical pages

Only pages exclusively tagged WeRead participate. A stored WeRead Book ID takes
priority. Recognized official page covers can also supply a catalog ID, including
numeric CDN paths where the directory and filename carry the same ID. Renames
reuse the matched page. Private uploads with distinct IDs stay separate.

If there is no ID match, the sync queries WeRead rows with the same title and
compares authors locally. An exact author match must have no conflicting word
count or publisher cover. If authors differ only in a recognized nationality
prefix, spacing or typography, the sync also requires matching positive word
counts and matching official cover evidence. An opaque publisher image is
supporting evidence only. The comparison leaves the stored author unchanged.

The sync rechecks source and identity evidence before writing the ID to the
original page. Ambiguous or insufficient evidence stops the book for review.
Matching by metadata never authorizes trashing another page. Only verified
same-ID aliases can enter the existing empty-page cleanup, which protects
distinct content and personal fields.

GitHub's two daily syncs use the official shelf
and notebook lists to plan up to 16 detailed book checks. Previously failed
or interrupted checks go first, followed by new books and changes signalled by
the official lists. The oldest checks rotate through the remaining slots, with
up to four reserved for this purpose when the priority list is full. Rotating
checks also catch changes that the overview cannot signal, such as a text edit
that leaves the counts unchanged. Each request starts at least three seconds
after the previous start. When quota retries are exhausted, the batch stops.

The existing Gist stores keyed fingerprints and queue progress, not book titles,
IDs, positions or notes. A book stays queued until its Notion sync succeeds. For
manual recovery, set `book_ids` to a comma-separated list of current WeRead IDs.
Leave it empty for the regular batch or select `full_sync` for an explicit scan
of every book. GitHub's separate chapter cache contains only public metadata.

`Refresh WeRead Heatmap` is scheduled separately at 14:25 and 22:55 Asia/Shanghai
(06:25 and 14:55 UTC), 25 minutes after each scheduled book sync. It can also
run on demand. Book sync and heatmap jobs share a queue so their
requests do not run at the same time. A book sync failure cannot skip the
heatmap workflow.

## Stable book identity

`WeRead Book ID` (rich text) is the durable identity for official and imported books. Sync backfills it when it can verify the ID, and updates a renamed book on the same Notion page. Legacy official cover IDs remain a fallback. Different IDs and non-WeRead sources are never merged by title. Duplicate upstream IDs are processed once per run.

The canonical page is pinned by its explicit ID, with the current official title preferred for legacy matches. Empty duplicate rows are moved to the recoverable trash only after identity, source, personal property and change checks. Rows containing unique content or personal fields remain intact and are reported. The Obsidian plugin reads all remaining same-ID sources into one managed Markdown file without a title chooser, failing closed on incomplete reads.
