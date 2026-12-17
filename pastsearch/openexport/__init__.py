"""The open-licence training export: the pure parts that decide what may leave.

detect.py reads licence evidence from one page's own HTML and headers,
signals.py parses opt-out and opt-in signals (robots.txt under RFC 9309,
Content Signals, TDMRep, aipref, noindex), and cluster.py groups near-duplicate
pages so that the most restrictive copy decides for all of them. Nothing here
touches the network, the store or an archive. The gate, the dry run, the
writer and the network recheck are built later and take their inputs from
these modules.
"""

__all__: list[str] = []
