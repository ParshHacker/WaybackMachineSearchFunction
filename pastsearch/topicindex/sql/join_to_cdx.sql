-- pastsearch join_to_cdx: every statement pastsearch.topicindex.census.join_to_cdx runs,
-- in the order it runs them. census() borrows set_threads and the view blocks, so both
-- jobs read CDX files the same way.
--
-- A word in double braces is filled in by census.py before the block runs: {{threads}}
-- with a positive integer, {{view}} with a generated view name, {{path}} and {{out}}
-- with a local path as a quoted SQL literal, {{union}} with the per-file views joined by
-- UNION ALL, {{source}} and {{key}} with checked SQL literals. A ? is bound by DuckDB.
--
-- Each CDX file is read one whole line at a time: the delimiter is chr(31), the unit
-- separator, which a CDX line never holds, and quoting is off, so a quote or a comma in
-- a URL is just a character. Blank lines and " CDX" header lines are skipped. A file
-- ending in .gz is read through gzip, several members included.

-- name: set_threads
SET threads = {{threads}}

-- name: view_cdx11
-- N b a m s k r M S V g: urlkey, timestamp, original, mimetype, statuscode, digest,
-- redirect, robotflags, length, offset, filename. [M] the field order.
CREATE TEMP VIEW {{view}} AS
SELECT f[1] AS urlkey, f[2] AS "timestamp", f[3] AS original, f[4] AS mimetype,
       f[5] AS statuscode, f[6] AS digest, f[9] AS length
FROM (
    SELECT string_split(line, ' ') AS f
    FROM read_csv({{path}}, columns = {'line': 'VARCHAR'}, header = false, delim = chr(31),
                  quote = '', escape = '', auto_detect = false, strict_mode = false,
                  hive_partitioning = false)
    WHERE line IS NOT NULL AND trim(line, chr(32) || chr(9) || chr(13)) <> ''
      AND NOT starts_with(line, ' CDX')
)

-- name: view_cdx9
-- N b a m s k r V g: urlkey, timestamp, original, mimetype, statuscode, digest,
-- redirect, offset, filename. There is no length. [M] the field order.
CREATE TEMP VIEW {{view}} AS
SELECT f[1] AS urlkey, f[2] AS "timestamp", f[3] AS original, f[4] AS mimetype,
       f[5] AS statuscode, f[6] AS digest, CAST(NULL AS VARCHAR) AS length
FROM (
    SELECT string_split(line, ' ') AS f
    FROM read_csv({{path}}, columns = {'line': 'VARCHAR'}, header = false, delim = chr(31),
                  quote = '', escape = '', auto_detect = false, strict_mode = false,
                  hive_partitioning = false)
    WHERE line IS NOT NULL AND trim(line, chr(32) || chr(9) || chr(13)) <> ''
      AND NOT starts_with(line, ' CDX')
)

-- name: view_cdxj
-- urlkey, timestamp and a JSON object whose url, mime, status, digest and length give
-- original, mimetype, statuscode, digest and length. A line whose JSON does not parse
-- keeps its urlkey and timestamp and has the other fields null. [M] the JSON key names.
CREATE TEMP VIEW {{view}} AS
SELECT urlkey, "timestamp",
       CASE WHEN json_valid(j) THEN json_extract_string(j, '$.url') END AS original,
       CASE WHEN json_valid(j) THEN json_extract_string(j, '$.mime') END AS mimetype,
       CASE WHEN json_valid(j) THEN json_extract_string(j, '$.status') END AS statuscode,
       CASE WHEN json_valid(j) THEN json_extract_string(j, '$.digest') END AS digest,
       CASE WHEN json_valid(j) THEN json_extract_string(j, '$.length') END AS length
FROM (
    SELECT split_part(line, ' ', 1) AS urlkey,
           split_part(line, ' ', 2) AS "timestamp",
           substr(line, length(split_part(line, ' ', 1))
                        + length(split_part(line, ' ', 2)) + 3) AS j
    FROM read_csv({{path}}, columns = {'line': 'VARCHAR'}, header = false, delim = chr(31),
                  quote = '', escape = '', auto_detect = false, strict_mode = false,
                  hive_partitioning = false)
    WHERE line IS NOT NULL AND trim(line, chr(32) || chr(9) || chr(13)) <> ''
      AND NOT starts_with(line, ' CDX')
)

-- name: view_cdx_part
-- One file's view as a part of the union below.
SELECT urlkey, "timestamp", original, mimetype, statuscode, digest, length
FROM {{view}}

-- name: view_cdx
-- The placeholder below is every file's view_cdx_part, joined by UNION ALL.
CREATE TEMP VIEW cdx AS
{{union}}

-- name: load_evidence
-- ? is the list of evidence Parquet files (section 4.1 of the Track B contract).
-- hive_partitioning = false: a "name=value" folder in the path (say "url=x") must
-- never become a column that hides the file's own column of that name.
CREATE TEMP TABLE evidence AS
SELECT CAST(url AS VARCHAR) AS url,
       CAST(urlkey_guess AS VARCHAR) AS urlkey_guess,
       CAST(evidence_date AS VARCHAR) AS evidence_date,
       CAST(evidence_year AS INTEGER) AS evidence_year
FROM read_parquet(?, union_by_name = true, hive_partitioning = false)

-- name: wanted
-- One row per (url, evidence_year), dated by its earliest evidence_date, which is
-- measured from 00:00:00 of that day.
CREATE TEMP TABLE wanted AS
SELECT url, evidence_year, min(evidence_date) AS evidence_date,
       try_strptime(min(evidence_date), '%Y-%m-%d') AS target
FROM evidence
WHERE url IS NOT NULL AND evidence_year IS NOT NULL AND evidence_date IS NOT NULL
GROUP BY url, evidence_year

-- name: count_wanted
SELECT count(*) AS n
FROM wanted

-- name: urlkeys_from_evidence
CREATE TEMP TABLE urlkeys AS
SELECT DISTINCT url, urlkey_guess AS urlkey
FROM evidence
WHERE url IS NOT NULL AND urlkey_guess IS NOT NULL AND urlkey_guess <> ''

-- name: urlkeys_parquet_columns
-- No rows: census.py reads the column names from the result's description.
SELECT * FROM read_parquet(?, hive_partitioning = false) LIMIT 0

-- name: urlkeys_from_parquet
CREATE TEMP TABLE urlkeys AS
SELECT DISTINCT CAST(url AS VARCHAR) AS url, CAST(urlkey AS VARCHAR) AS urlkey
FROM read_parquet(?, hive_partitioning = false)
WHERE url IS NOT NULL AND urlkey IS NOT NULL AND CAST(urlkey AS VARCHAR) <> ''

-- name: urlkeys_from_csv
-- The header line "url,urlkey" is checked by census.py before this block runs.
CREATE TEMP TABLE urlkeys AS
SELECT DISTINCT url, urlkey
FROM read_csv(?, header = true, columns = {'url': 'VARCHAR', 'urlkey': 'VARCHAR'},
              delim = ',', quote = '"', escape = '"', auto_detect = false,
              hive_partitioning = false)
WHERE url IS NOT NULL AND urlkey IS NOT NULL AND urlkey <> ''

-- name: captures
-- A capture is a 2xx text/html line with a real 14-digit timestamp and a digest, under
-- a urlkey some wanted URL has.
CREATE TEMP TABLE captures AS
SELECT urlkey, capture_ts, digest, ts
FROM (
    SELECT urlkey, "timestamp" AS capture_ts, digest,
           try_strptime("timestamp", '%Y%m%d%H%M%S') AS ts
    FROM cdx
    WHERE starts_with(statuscode, '2')
      AND lower(trim(split_part(mimetype, ';', 1))) = 'text/html'
      AND regexp_full_match("timestamp", '[0-9]{14}')
      AND digest IS NOT NULL AND digest NOT IN ('', '-')
      AND urlkey IN (SELECT urlkey FROM urlkeys)
)
WHERE ts IS NOT NULL

-- name: resolve
-- The capture nearest to the evidence day within its year; when the year has none, the
-- nearest within ? seconds (window_days * 86400), inclusive. Ties go to the earlier
-- timestamp, then the smaller digest. first_ts is the earliest capture with the same
-- urlkey and digest: the text existed unchanged from then.
CREATE TEMP TABLE resolved AS
WITH candidates AS (
    SELECT w.url, w.evidence_year, c.urlkey, c.capture_ts, c.digest,
           CASE WHEN year(c.ts) = w.evidence_year THEN 0 ELSE 1 END AS tier,
           abs(date_diff('second', w.target, c.ts)) AS distance
    FROM wanted AS w
    JOIN urlkeys AS k ON k.url = w.url
    JOIN captures AS c ON c.urlkey = k.urlkey
    WHERE w.target IS NOT NULL
),
ranked AS (
    SELECT *,
           row_number() OVER (
               PARTITION BY url, evidence_year
               ORDER BY tier, distance, capture_ts, digest, urlkey
           ) AS rn
    FROM candidates
    WHERE tier = 0 OR distance <= ?
),
firsts AS (
    SELECT urlkey, digest, min(capture_ts) AS first_ts
    FROM captures
    GROUP BY urlkey, digest
)
SELECT r.url, r.evidence_year, r.urlkey, r.capture_ts, r.digest, f.first_ts
FROM ranked AS r
JOIN firsts AS f ON f.urlkey = r.urlkey AND f.digest = r.digest
WHERE r.rn = 1

-- name: count_resolved
SELECT count(*) AS n
FROM resolved

-- name: write_resolutions
-- The resolution file of section 4.2 of the Track B contract.
COPY (
    SELECT CAST(url AS VARCHAR) AS url,
           CAST(evidence_year AS INTEGER) AS evidence_year,
           CAST(urlkey AS VARCHAR) AS urlkey,
           CAST(capture_ts AS VARCHAR) AS capture_ts,
           CAST(digest AS VARCHAR) AS digest,
           CAST(first_ts AS VARCHAR) AS first_ts
    FROM resolved
    ORDER BY url, evidence_year
) TO {{out}} (
    FORMAT parquet,
    COMPRESSION zstd,
    KV_METADATA {pastsearch_resolution_schema: '1', resolution_source: {{source}}, key: {{key}}}
)
