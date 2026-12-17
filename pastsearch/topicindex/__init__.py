"""The open topic index: dated topic-to-URL evidence, its public export and its join projection.

Evidence rows (a URL, the topic label that pointed at it, and the day of that
pointer) live in Parquet under ``data_root/evidence``, in the one schema of
``pastsearch.topicindex.schema``. ``pastsearch.topicindex.export`` turns them
into a licence-checked, exclusion-filtered export, and
``pastsearch.topicindex.cdxj`` writes and reads the CDXJ projection that joins
an export to an archive's captures.

This file imports nothing, so each module is imported by its full name.
"""

__all__: list[str] = []
