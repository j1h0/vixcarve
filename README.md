# vixcarve

vixcarve reads residue of deleted rows in SQL Server 2025 vector indexes (DiskANN) and their base tables from copies of the data file (mdf) and the log file (ldf). It does not connect to a server, uses only the Python standard library, and opens files read-only.

It is the proof-of-concept tool of the paper *Forensic Residue of Deleted Rows in the DiskANN Vector Index of SQL Server 2025* (submitted).

## Usage

```
python3 vixcarve.py mdf <data file copy> -o <result.json> [--no-restore-first-byte]
python3 vixcarve.py ldf <log file copy>  -o <result.json>
```

- `mdf`: reads page headers, PFS allocation status, edge rows of the vector index internal table, and base table rows with vector values. Each row is classified as `live`, `ghost`, `old-slot` (slot on a deallocated page) or `free` (location referenced by no slot). Deleted ids are identified in three ways from the file alone: ids that own residual edge rows, ids that appear as owners or neighbors in residual edge rows, and ids with residual vector values, each absent from the live base table.
- `ldf`: restores the first byte of each 512-byte sector of a log block, then parses edge row records, base table delete records, and transaction begin/end records with timestamps.

Copy the files to local disk before running; reading over a network share is slow.

## Versions

- `v0.1.0` (tag): the first release, before the preregistered experiments.
- `v0.3.0` (tag): the version evaluated in the preregistered experiments of the paper. It adds first byte restoration (below). Use `--no-restore-first-byte` to reproduce v0.2 results. The result file records the setting (`tool`, `config.restore_first_byte`).
- v0.2 (inside `v0.3.0` with the option off): adds a post hoc heuristic that excludes edge rows containing ids larger than the largest node id seen in the file. It was then tested on new data in the preregistered experiments of the paper.

## First byte restoration (v0.3.0, mdf)

In the 50% deletion conditions of the paper, some old edge pages differed from their pre-deletion state in one byte: page offset 96 (first byte of the first edge row) had changed from 0x30 to 0x00, so the signature search missed the first row of the page. vixcarve restores that byte in memory (the file copy is never written) when all of these hold:

- page type 20, slot count 0, and page offset 96 is 0x00 followed by `00 08 00`;
- the page object number and index id equal those of a page on which a live edge row was found;
- with the byte set to 0x30, the row parses as a complete edge row (`parse_row`).

Restored rows carry `"restored_first_byte": true` (class `free`, since no slot references them); the summary has `restored_first_byte_rows`. Rows of other pages are unchanged, so results with the option off equal v0.2.

Limitations: the rule is derived from observations on one product version and one table layout after the experiments (post hoc). The cause of the byte change and the meaning of page type 20 are not confirmed from documentation. The null bitmap of the restored row is not checked (it varies between old rows in the observed files), so a restored row is a lead, as every row. Pages of other shapes are not restored. Unit tests: `python3 -m unittest discover -s tests`.

## Scope and limitations

Tested only on SQL Server 2025 RTM (Express edition) with the table layout used in the paper (an int key, a title column, and a 384-dimensional float32 vector column). Other layouts, versions or index types may need changes. Results are leads to be verified, not conclusions.

## License

MIT
