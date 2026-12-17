"""Model slots for the librarian: profiles, the model endpoint client, the packer and the verifier.

A model is a profile (``pastsearch.ai.profile``), not code. ``pastsearch.ai.llm``
talks to the operator's OpenAI-compatible model server with its own HTTP
client, never through the archive client. The modules of this package import
each other by full name, so this file holds no imports.
"""

__all__: list[str] = []
