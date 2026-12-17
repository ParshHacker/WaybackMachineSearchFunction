"""Bulk sources of dated topic evidence: the DMOZ directory and Wikipedia link facts.

Each module reads a local dump and hands evidence rows (one schema, see
pastsearch.topicindex.schema) to a writer that stores them as Parquet. Nothing
here touches the network or an archive.
"""

__all__: list[str] = []
