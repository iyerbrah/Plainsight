# Held-out dataset: Chinook

A sample database for a digital music store: artists, albums, tracks, genres, media types,
playlists, customers, employees, invoices and invoice lines.

- **Source:** https://github.com/lerocha/chinook-database
- **File used:** `ChinookDatabase/DataSources/Chinook_Sqlite.sqlite` at commit
  `7f67772503d71ba90f19283c38e93923addb43fa`
  (https://raw.githubusercontent.com/lerocha/chinook-database/7f67772503d71ba90f19283c38e93923addb43fa/ChinookDatabase/DataSources/Chinook_Sqlite.sqlite),
  1,007,616 bytes, SHA-256 `7651ba378ac2fcd0dfc3c66fb101f7a7eed3ba39a612ec642b96e20702061f15`.
- **Licence:** MIT-style permissive licence, "Copyright (c) 2008-2024 Luis Rocha", read from the
  repository's own licence file: https://github.com/lerocha/chinook-database/blob/master/LICENSE.md
  (GitHub's licence detector reports it as "Other" because of the extra title line, but the text is
  the MIT permission notice). The notice is reproduced below, as the licence requires.
- **Checked and downloaded:** 13 December 2026, with the user's approval.

## How the CSVs were made

Each of the 11 tables in the SQLite file was exported with Python's built-in `sqlite3` and `csv`
modules to `<Table>.csv`, with a header row and values as stored. The SQLite file itself was then
deleted. Row counts: Album 347, Artist 275, Customer 59, Employee 8, Genre 25, Invoice 412,
InvoiceLine 2,240, MediaType 5, Playlist 18, PlaylistTrack 8,715, Track 3,503.

Invoice dates in this version run from 2021-01-01 to 2025-12-22 (older releases of Chinook use
2009-2013).

No notes are written for this database on purpose: the agent has to draft its own.

## Licence text

```
Chinook Database
--------------------------------------
Copyright (c) 2008-2024 Luis Rocha

Permission is hereby granted, free of charge, to any person obtaining a copy of this software and associated
documentation files (the "Software"), to deal in the Software without restriction, including without limitation
the rights to use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies of the Software, and
to permit persons to whom the Software is furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all copies or substantial portions of the Software.
THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.
```
