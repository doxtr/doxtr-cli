"""Sphinx configuration for doxtr-cli end-to-end test harness."""

project = "Doxtr CLI Harness"
copyright = "2026, Doxtr"
author = "Doxtr"
version = "0.3.0"
release = "0.3.0"

extensions = [
    "doxtr_theme_aubergine",
]

html_theme = "doxtr_aubergine"
html_static_path = ["_static"]

latex_documents = [
    ("index", "doxtr.tex", "Doxtr CLI Harness", "Doxtr", "manual"),
]

epub_basename = "doxtr"
epub_title = project
epub_author = author
