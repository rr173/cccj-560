"""Station-scoped, group-atomic calibration history built on django-reversion.

The public entry points live in :mod:`calibration.service` (in-process),
:mod:`calibration.client` (HTTP client) and :mod:`calibration.views` (HTTP
server).  See ``calibration/README.rst`` for the operating model, the HTTP
contract and the east -> west handover procedure.
"""
