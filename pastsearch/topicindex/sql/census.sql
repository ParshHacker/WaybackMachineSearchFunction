-- pastsearch census: counts over the view cdx(urlkey, timestamp, original, mimetype,
-- statuscode, digest, length), all VARCHAR. pastsearch.topicindex.census builds that
-- view from local CDX files and runs each block below once.
--
-- APPROX_DISTINCT( is a placeholder: census() turns it into approx_count_distinct(
-- (HyperLogLog) by default, or into count(DISTINCT  when the caller asks for exact
-- counts. A ? is the top_n bound. Ties are broken by byte order, which is DuckDB's
-- default order for VARCHAR.

-- name: lines
SELECT count(*) AS n
FROM cdx

-- name: distinct_urlkeys
SELECT APPROX_DISTINCT(urlkey) AS n
FROM cdx

-- name: distinct_hosts
-- The host of a line is everything in its urlkey before the first ")".
SELECT APPROX_DISTINCT(split_part(urlkey, ')', 1)) AS n
FROM cdx

-- name: years
-- Only a timestamp that starts with four digits has a year.
SELECT substr("timestamp", 1, 4) AS year, count(*) AS n
FROM cdx
WHERE regexp_full_match(substr("timestamp", 1, 4), '[0-9]{4}')
GROUP BY 1
ORDER BY 1

-- name: status
-- A missing status code is counted under "-", as a CDX line writes it.
SELECT coalesce(statuscode, '-') AS code, count(*) AS n
FROM cdx
GROUP BY 1
ORDER BY 1

-- name: mime_top
SELECT coalesce(mimetype, '-') AS mime, count(*) AS n
FROM cdx
GROUP BY 1
ORDER BY n DESC, mime ASC
LIMIT ?

-- name: fanout_top
-- Fan-out is the number of CDX lines (captures) a urlkey has.
SELECT urlkey, count(*) AS n
FROM cdx
GROUP BY 1
ORDER BY n DESC, urlkey ASC
LIMIT ?
