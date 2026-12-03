# vixcarve

vixcarve reads residue of deleted rows in SQL Server 2025 vector indexes (DiskANN) and their base tables from copies of the data file (mdf) and the log file (ldf). It does not connect to a server, uses only the Python standard library, and opens files read-only.

It is the proof-of-concept tool of the paper *Forensic residue of deleted rows in SQL Server 2025 vector indexes* (submitted).

## Usage

```
python3 vixcarve.py mdf <data file copy> -o <result.json>
python3 vixcarve.py ldf <log file copy>  -o <result.json>
```

- `mdf`: reads page headers, PFS allocation status, edge rows of the vector index internal table, and base table rows with vector values. Each row is classified as `live`, `ghost`, `old-slot` (slot on a deallocated page) or `free` (location referenced by no slot). Deleted ids are identified in three ways from the file alone: ids that own residual edge rows, ids that appear as owners or neighbors in residual edge rows, and ids with residual vector values, each absent from the live base table.
- `ldf`: restores the first byte of each 512-byte sector of a log block, then parses edge row records, base table delete records, and transaction begin/end records with timestamps.

Copy the files to local disk before running; reading over a network share is slow.

## Versions

- `v0.1.0` (tag): the version evaluated in the paper.
- `main`: adds a post hoc heuristic (v0.2) that excludes edge rows containing ids larger than the largest node id seen in the file. It has not been validated on new data.

## Scope and limitations

Tested only on SQL Server 2025 RTM (Express edition) with the table layout used in the paper (an int key, a title column, and a 384-dimensional float32 vector column). Other layouts, versions or index types may need changes. Results are leads to be verified, not conclusions.

## License

MIT
