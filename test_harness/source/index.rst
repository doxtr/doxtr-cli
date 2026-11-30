Doxtr CLI End-to-End Harness
=============================

This document validates dual light/dark PDF generation, HTML rendering with announcement
banners, artifact bundling, Nginx config syntax checking, and multi-version HTTP serving.

.. note::

   Both light and dark builds should render legible styling and WCAG-compliant contrast.

.. code-block:: python

   def release_status() -> str:
       return "verified"
