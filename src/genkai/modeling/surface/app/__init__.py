"""User entry points: ``jobs`` (the ``genkai-surface`` job-file command), ``pipeline``
(multi-step automatic wiring), ``random_jobs`` (library-based random pipeline generator),
``report`` (one-click Markdown/JSON summary and multi-view preview generator) and ``setup``
(the installer wizard that ``install.sh`` runs). Methods are started in subprocesses by module
name, so the entry layer does not import builder or screening code directly.
"""
