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

### Start dates

1. Read `book.startReadingTime` from the normal progress request. Earlier
   syncs could label a later restart as official. Each scheduled batch checks
   previously unverified dates, including those carrying the old label.
   On success the queue stores a keyed digest of the book and confirmed day.
   Subsequent batches skip history only when that day still matches one
   official Notion page and progress reports the same day or omits the start.
2. For new, estimated, unverified or conflicting starts, check
   [single-book history](https://github.com/Tencent/WeChatReading/blob/main/skills/book.md)
   with the exact `bookId`, including IDs of personal imports. Prefer
   `readingBookDate`, then `readDetail.beginReadingDate`. If the two disagree
   on the calendar day, leave the start fields unchanged. Daily time buckets
   can begin later than the first read.
3. An empty history preserves a verified date. For an unverified book, use
   the explicit progress start if available. Otherwise retain the earliest
   observed activity (a personal note or a position with positive reading
   or listening time) and mark it as an estimate. Estimates can only fill a
   blank date or move an earlier estimate back. Leave dates with custom
   provenance, time components or ranges untouched.
4. Keep `Year Started` aligned with the saved date. Fill `Start Date Source`
   even if confirmation changes only the source. Date metadata belongs in
   properties. The sync does not insert or remove paragraphs for date changes.
5. A timeout, 5xx or rate limit on history defers further history requests
   for this run. Honor the cooldown and continue with progress and notes.
   Retry unresolved dates when the book next comes up. A long global
   cooldown, authentication failure or mismatched book ID still stops the
   affected work.

The sync creates the `Start Date Source` text property if it is missing.
Dates use Asia/Shanghai. Ignore invalid or missing timestamps, publication
dates, import dates and zero-duration position records.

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
