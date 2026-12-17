"""Sphinx configuration for selected YETI-MCP run notebooks.

Notebook cells are displayed from saved outputs. The build does not execute
them and does not need the MCP server, a container runtime, or a scheduler.
"""

from __future__ import annotations

project = "YETI-MCP"
author = "YETI-MCP"
release = "0.10.0"

extensions = ["myst_nb", "sphinx_rtd_theme"]
nb_execution_mode = "off"
nb_execution_timeout = 0
myst_heading_anchors = 3
myst_enable_extensions = ["colon_fence", "deflist"]

exclude_patterns = [
    "_build",
    "requirements.txt",
    "**.ipynb_checkpoints",
    "run_reports/catalog.json",
    "zh",
]

language = "en"
templates_path = ["_templates"]
html_static_path = ["_static"]
html_context = {
    "other_lang_dir": "zh",
    "other_lang_label": "Chinese",
    "display_github": True,
    "github_user": "zjx-14",
    "github_repo": "YETI-MCP",
    "github_version": "main",
    "conf_py_path": "/docs/rtd/",
}

html_theme = "sphinx_rtd_theme"
html_title = "YETI-MCP"
html_css_files = ["yeti.css"]
html_theme_options = {
    "navigation_depth": 2,
    "collapse_navigation": False,
    "prev_next_buttons_location": "both",
    "style_external_links": True,
}
